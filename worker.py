"""Executed ONLY as the individual workload account, never as root or engine."""
import hashlib, json, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path
from model import CONFIG, CONTROL, WORK, SLOTS, HEX, Deploy, authorize
from planner import release_plan

os.umask(0o027)

def write(path, value):
    tmp = path.with_name(path.name+'.tmp')
    tmp.unlink(missing_ok=True)
    with tmp.open('x') as f: json.dump(value,f)
    os.replace(tmp,path)

def run(args, cwd=None, env=None, capture=True):
    result=subprocess.run(args,cwd=cwd,env=env,check=True,stdout=subprocess.PIPE if capture else subprocess.DEVNULL,stderr=subprocess.DEVNULL,text=True,timeout=540)
    return result.stdout.strip() if capture else ''

def base_env(root):
    return {'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':str(root),'LANG':'C.UTF-8','GIT_TERMINAL_PROMPT':'0','GIT_CONFIG_NOSYSTEM':'1','GIT_CONFIG_GLOBAL':'/dev/null','PIP_DISABLE_PIP_VERSION_CHECK':'1'}

def digest(path):
    with path.open('rb') as f: return hashlib.file_digest(f,'sha256').hexdigest()

def inside(root, relative):
    p=(root/relative).resolve(strict=True)
    if not p.is_relative_to(root.resolve()) or not p.is_file(): raise ValueError('Invalid entry')
    return p

def build(slot, cfg, root):
    req=Deploy.model_validate_json((CONTROL/slot/'request.json').read_text()); authorize(req,cfg)
    steps=[]
    def step(name, status): steps.append({'name':name,'status':status})
    env=base_env(root); releases=root/'releases'; releases.mkdir(exist_ok=True)
    if slot=='minecraft':
        run(['/usr/bin/java','-version'],env=env); step('runtime: Java','verified')
        artifact=Path('/opt/adaptive-engine/artifacts/server.jar'); sha=cfg[slot]['sha256']
        if len(sha)!=64 or digest(artifact)!=sha: raise ValueError('Artifact mismatch')
        release=releases/sha; ready=(release/'server.jar').is_file() and digest(release/'server.jar')==sha
        if not ready:
            release.mkdir(exist_ok=True); shutil.copyfile(artifact,release/'server.jar')
        step('verified Minecraft artifact','skipped' if ready else 'executed')
        data=root/'data'; data.mkdir(exist_ok=True)
        (data/'eula.txt').write_text('eula=true\n')
        properties=data/'server.properties'
        if not properties.exists(): properties.write_text(f"server-ip=127.0.0.1\nserver-port={int(cfg[slot]['port'])}\n")
        step('EULA','verified')
        return sha, steps
    py=slot=='telegram'
    runtime=run(['/usr/bin/python3' if py else '/usr/bin/node','--version'],env=env)
    step('runtime: '+runtime[:80],'verified')
    if not py: run(['/usr/bin/npm','--version'],env=env)
    remote=run(['/usr/bin/git','ls-remote','--exit-code','--',req.repo,'refs/heads/'+req.branch],env=env)
    sha=remote.split()[0]
    if not HEX.fullmatch(sha): raise ValueError('Invalid commit')
    step('resolve Git revision','verified')
    release=releases/sha
    marker=release/'.adaptive-ready.json'
    meta={}
    if marker.is_file():
        try: meta=json.loads(marker.read_text())
        except (ValueError,OSError): pass
    ready=meta.get('runtime')==runtime and meta.get('repo')==req.repo and release.is_dir()
    if ready:
        try:
            if py:
                inside(release,req.entry); dep=meta['dependency']; ready=bool(re.fullmatch(r'[0-9a-f]{64}',dep)) and (root/'deps'/dep/'bin/python').is_file()
            else: ready=(release/'package-lock.json').is_file() and (release/'node_modules').is_dir()
        except (ValueError,KeyError,OSError): ready=False
    if ready:
        for name, execute in release_plan(ready=True,dependency_ready=True,python=py): step(name,'executed' if execute else 'skipped')
        return sha,steps
    # Do not overwrite an existing release, which may be in use. An administrator can repair it.
    if release.exists(): raise ValueError('Existing release incomplete or runtime changed; repair offline')
    staging=Path(tempfile.mkdtemp(prefix='.stage-',dir=releases))
    try:
        run(['/usr/bin/git','clone','--depth','1','--single-branch','--branch',req.branch,'--',req.repo,str(staging)],env=env)
        if run(['/usr/bin/git','rev-parse','HEAD'],cwd=staging,env=env)!=sha: raise ValueError('Remote changed; retry')
        step('checkout','executed')
        if py:
            inside(staging,req.entry)
            requirements=staging/'requirements.txt'
            if requirements.exists(): inside(staging,'requirements.txt')
            # Conservative cache: requirements plus source revision when requirements contain local references.
            raw=requirements.read_bytes() if requirements.is_file() else b''
            # Reuse only simple pinned package lists; complex requirements are keyed by commit.
            simple=all(not l.strip() or l.strip().startswith(b'#') or re.fullmatch(rb'[A-Za-z0-9_.-]+(?:\[[A-Za-z0-9_,.-]+\])?==[A-Za-z0-9_.+!-]+',l.strip()) for l in raw.splitlines())
            dep=hashlib.sha256(runtime.encode()+b'\0'+raw+(b'' if simple else sha.encode())).hexdigest()
            deps=root/'deps'; deps.mkdir(exist_ok=True); venv=deps/dep
            dependency_ready=(venv/'.ready').is_file() and (venv/'bin/python').is_file()
            plan=dict(release_plan(ready=False,dependency_ready=dependency_ready,python=True))
            if plan['dependencies']:
                if venv.exists(): shutil.rmtree(venv)
                run(['/usr/bin/python3','-m','venv',str(venv)],env=env)
                if requirements.is_file(): run([str(venv/'bin/python'),'-m','pip','install','-r',str(requirements)],cwd=staging,env=env,capture=False)
                (venv/'.ready').touch()
            step('dependencies','executed' if plan['dependencies'] else 'skipped'); step('build','skipped')
            meta={'runtime':runtime,'repo':req.repo,'dependency':dep}
        else:
            inside(staging,'package-lock.json'); inside(staging,'package.json')
            run(['/usr/bin/npm','ci','--no-audit','--no-fund'],cwd=staging,env=env,capture=False); step('dependencies','executed')
            run(['/usr/bin/npm','run','build','--if-present'],cwd=staging,env=env,capture=False); step('build','executed')
            meta={'runtime':runtime,'repo':req.repo}
        write(staging/'.adaptive-ready.json',meta); staging.rename(release)
        return sha,steps
    finally:
        if staging.exists(): shutil.rmtree(staging)

def launch(slot,cfg,root):
    active=json.loads((CONTROL/slot/'active.json').read_text()); req=Deploy.model_validate(active['request']); authorize(req,cfg)
    sha=active['release']; assert HEX.fullmatch(sha)
    release=root/'releases'/sha; env=base_env(root)|req.env
    if slot=='telegram':
        dep=json.loads((release/'.adaptive-ready.json').read_text())['dependency']
        if not HEX.fullmatch(dep): raise ValueError('Invalid dependency')
        args=[str(root/'deps'/dep/'bin/python'),str(inside(release,req.entry))]; cwd=release
    elif slot=='website':
        env|={'PORT':str(cfg[slot]['port']),'HOST':'127.0.0.1','HOSTNAME':'127.0.0.1','NODE_ENV':'production'}
        args=['/usr/bin/npm','start']; cwd=release
    else:
        args=['/usr/bin/java','-Xms512M','-Xmx1024M','-jar',str(release/'server.jar'),'nogui']; cwd=root/'data'
    os.chdir(cwd); os.execve(args[0],args,env)

if __name__=='__main__':
    if len(sys.argv)!=3 or sys.argv[1] not in ('build','run') or sys.argv[2] not in SLOTS: sys.exit(2)
    mode,slot=sys.argv[1:]; root=WORK/slot; cfg=json.loads(CONFIG.read_text())
    if mode=='run': launch(slot,cfg,root)
    else:
        result=root/'result.json'
        try:
            release,steps=build(slot,cfg,root); write(result,{'ok':True,'release':release,'steps':steps})
        except Exception as e:
            # Do not log command arguments, environment values or arbitrary child output.
            write(result,{'ok':False,'error':type(e).__name__}); sys.exit(1)
