"""Minecraft build/run/cleanup. Runs only as the assigned workload UID."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import zipfile
from pathlib import Path
from model import CONFIG,CONTROL,WORK
from mc_instances import SLOTS,Spec,max_heap
from mc_runtime import find_java
import minecraft as mc
import mc_console
import mc_settings

os.umask(0o027)

def read(path):return json.loads(path.read_text())
def write(path,data):
    tmp=path.with_name(path.name+'.tmp');tmp.unlink(missing_ok=True)
    with tmp.open('x') as f:json.dump(data,f)
    tmp.replace(path)

def env(root):return {'PATH':'/usr/bin:/bin','HOME':str(root),'LANG':'C.UTF-8'}

def clean(root):
    # No privileges; symlinks are unlinked, never traversed by rmtree.
    for p in root.iterdir():
        if p.is_dir() and not p.is_symlink():shutil.rmtree(p)
        else:p.unlink()

def pack_properties(path):
    # Preserve only known gameplay settings. Never import network/authentication settings or
    # arbitrary properties with escaped names/continued lines from a third-party archive.
    allowed={'level-type','level-name','level-seed','generator-settings','difficulty','gamemode',
             'max-players','view-distance','simulation-distance','motd','spawn-protection',
             'allow-flight','allow-nether','hardcore','pvp','force-gamemode','generate-structures',
             'max-world-size','spawn-monsters','spawn-animals','spawn-npcs','white-list',
             'enforce-whitelist','max-tick-time','enable-command-block','sync-chunk-writes'}
    settings={}
    if path.exists():
        if path.stat().st_size>256*1024:raise ValueError('Pack server.properties too large')
        for line in path.read_text(errors='replace').splitlines():
            key,sep,value=line.partition('=')
            if not sep or key not in allowed or len(value)>4096 or value.endswith('\\') or any(ord(ch)<32 for ch in value):continue
            if key=='level-name' and not re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}',value):continue
            settings[key]=value
    settings.update({'online-mode':'true','enable-rcon':'false','enable-query':'false'})
    path.write_text(''.join(f'{k}={v}\n' for k,v in settings.items()))

def copy_payload(source: Path, destination: Path):
    """
    Copy payload contents without inheriting
    permissions, SGID, timestamps or extended attributes.
    """
    if source.is_symlink() or not source.is_dir():
        raise ValueError('Invalid payload directory')

    destination.mkdir(
        mode=0o750,
        parents=True,
        exist_ok=True
    )

    for item in source.iterdir():
        target = destination / item.name

        if item.is_symlink():
            raise ValueError(
                'Symbolic links are not allowed in payload'
            )

        if item.is_dir():
            copy_payload(item, target)

        elif item.is_file():
            shutil.copyfile(item, target)
            target.chmod(0o640)

        else:
            raise ValueError('Unsupported payload file')

def legacy_launcher(stage,game,coordinate):
    """Select only the exact expected Forge launcher, never an arbitrary JAR."""
    if not re.fullmatch(re.escape(game)+r'-[0-9]+(?:\.[0-9]+){2,3}(?:-'+re.escape(game)+r')?',coordinate):
        raise ValueError('Invalid legacy Forge coordinate')
    base=coordinate.removesuffix('-'+game)
    candidates=tuple(dict.fromkeys('forge-'+c+suffix+'.jar' for c in (coordinate,base) for suffix in ('','-universal')))
    rejected=[]
    for name in candidates:
        path=stage/name
        if path.is_symlink():
            rejected.append(f'{name}: symbolic link');continue
        if not path.is_file():continue
        try:
            with zipfile.ZipFile(path) as jar:
                info=jar.getinfo('META-INF/MANIFEST.MF')
                # Signed legacy Forge JARs may have thousands of per-entry
                # digest attributes. Only the bounded main section matters.
                with jar.open(info) as manifest:
                    prefix=manifest.read(65536)
                normalized=prefix.replace(b'\r\n',b'\n').replace(b'\r',b'\n')
                main,separator,_=normalized.partition(b'\n\n')
                if not separator and info.file_size>len(prefix):
                    rejected.append(f'{name}: main manifest section exceeds 64 KiB');continue
                # JAR manifests use a leading space for continuation lines.
                main=main.replace(b'\n ',b'')
                classes=re.findall(rb'(?mi)^Main-Class:[ \t]*([^\r\n]+)',main)
                if len(classes)!=1 or not classes[0].strip():
                    rejected.append(f'{name}: missing or ambiguous Main-Class');continue
        except (OSError,ValueError,KeyError,RuntimeError,zipfile.BadZipFile,NotImplementedError) as e:
            rejected.append(f'{name}: invalid manifest ({type(e).__name__})');continue
        return path
    if rejected:
        print('Legacy Forge launcher rejected: '+'; '.join(rejected),file=sys.stderr)
    else:
        print('Legacy Forge launcher not found; expected: '+', '.join(candidates),file=sys.stderr)
    raise ValueError('Legacy Forge installer did not produce the expected server JAR; inspect build journal')


def build(slot,root,cfg):
    control=CONTROL/slot; entry=read(control/'plan.json');spec=Spec.model_validate(entry['spec']);plan=entry['plan'];java=find_java(cfg,plan['java_major'])
    data=root/'data';marker=data/'.adaptive-instance.json'
    if data.exists():
        if marker.is_file() and read(marker).get('id')==entry['id'] and read(marker).get('plan')==plan:return
        raise ValueError('Existing instance data; delete or repair offline')
    stage=Path(tempfile.mkdtemp(prefix='.stage-',dir=root))
    stage.chmod(0o750)
    try:
        copy_payload(control / 'payload', stage)
        for name,sha in plan['payload_sha256'].items():
            file=stage/name
            if not file.resolve().is_relative_to(stage.resolve()) or mc.hash_file(file)!=sha:raise ValueError('Payload integrity mismatch')
        if spec.loader in ('forge','neoforge'):
            # Execute only the official verified installer as this slot's unprivileged user.
            installer=spec.loader+'-installer.jar'
            legacy=plan.get('legacy_forge')
            if legacy:
                # Old installers use this Mojang server filename, not server.jar.
                shutil.copyfile(stage/'server.jar',stage/f'minecraft_server.{spec.version}.jar')
            subprocess.run([java,'-jar',installer,'--installServer'],cwd=stage,env=env(root),check=True,timeout=1500)
            (stage/installer).unlink(missing_ok=True)
            if legacy:
                launcher=legacy_launcher(stage,spec.version,legacy['coordinate'])
                shutil.copyfile(launcher,stage/'adaptive-forge-server.jar')
            elif not (stage/plan['args'][0][1:]).is_file():raise ValueError('Loader installer lacks supported unix_args.txt')
        (stage/'eula.txt').write_text('eula=true\n')
        pack_properties(stage/'server.properties')
        if spec.white_list is not None:
            with (stage/'server.properties').open('a') as f:
                f.write('white-list='+str(spec.white_list).lower()+'\n')
        mc.update_properties(stage/'server.properties',spec.port,cfg.get('bind_address','127.0.0.1'))
        write(stage/'.adaptive-instance.json',{'id':entry['id'],'plan':plan})
        stage.rename(data)
    finally:
        if stage.exists():shutil.rmtree(stage)

def launch(slot,root,cfg):
    entry=read(CONTROL/slot/'launch.json');spec=Spec.model_validate(entry['spec']);plan=entry['plan'];data=root/'data'
    if spec.memory_mb>max_heap(cfg):raise ValueError('Java heap exceeds administrator limit')
    if not cfg.get('enabled') or spec.port not in mc.port_range(cfg):raise ValueError('Minecraft disabled or port outside range')
    if read(data/'.adaptive-instance.json')!={'id':entry['id'],'plan':plan}:raise ValueError('Instance data mismatch')
    java=find_java(cfg,plan['java_major'])
    if spec.loader in ('vanilla','fabric'):
        name='fabric.jar' if spec.loader=='fabric' else 'server.jar'
        if mc.hash_file(data/name)!=plan['payload_sha256'][name]:raise ValueError('Launcher integrity mismatch')
    mc.update_properties(data/'server.properties',spec.port,cfg.get('bind_address','127.0.0.1'))
    (data/'eula.txt').write_text('eula=true\n')
    jvm_args=[]
    if legacy:=plan.get('legacy_forge'):
        mitigation=legacy['log4j_arg']
        name=mitigation.removeprefix('-Dlog4j.configurationFile=')
        if name not in ('log4j2_17-111.xml','log4j2_112-116.xml') or mc.hash_file(data/name)!=plan['payload_sha256'][name]:
            raise ValueError('Legacy Forge Log4j mitigation missing or modified')
        launcher=data/'adaptive-forge-server.jar'
        if launcher.is_symlink() or not launcher.is_file():raise ValueError('Legacy Forge server JAR missing')
        jvm_args.append(mitigation)
    args=[java,'-Xms512M',f'-Xmx{spec.memory_mb}M',*jvm_args,*plan['args'],'nogui']
    mc_console.attach_stdin(slot)
    os.chdir(data);os.execve(java,args,env(root))

if __name__=='__main__':
    if len(sys.argv)!=3 or sys.argv[1] not in ('build','run','clean','settings') or sys.argv[2] not in SLOTS:sys.exit(2)
    mode,slot=sys.argv[1:];root=WORK/slot;cfg=read(CONFIG)['minecraft']
    if mode=='clean':clean(root)
    elif mode=='run':launch(slot,root,cfg)
    elif mode=='settings':mc_settings.apply(root,read(CONTROL/slot/'settings.json'))
    else:
        try:build(slot,root,cfg);write(root/'result.json',{'ok':True})
        except Exception as e:
            print(
                'Minecraft build failed:',
                type(e).__name__,
                file=sys.stderr
            )

            traceback.print_exc(file=sys.stderr)

            write(root/'result.json', {'ok': False})
            sys.exit(1)
