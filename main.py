import concurrent.futures, http.client, json, os, socket, stat, subprocess, threading, time, uuid
from pathlib import Path
from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from model import CONFIG, CONTROL, WORK, JOBS, SLOTS, HEX, Deploy, authorize
from planner import activation_plan
import minecraft as mc
import mc_instances as instances
from mc_runtime import ensure_java

def current_mc_request():
    p=CONTROL/'minecraft'/'active.json'
    return Deploy.model_validate(json.loads(p.read_text())['request']) if p.exists() else None

def check_mc_port(req,cfg):
    port=mc.selected_port(req,cfg['minecraft'])
    if port in instances.reserved_ports(): raise ValueError('Minecraft port is reserved by another instance')
    current=current_mc_request()
    if current and active('minecraft') and mc.selected_port(current,cfg['minecraft'])==port:
        return
    if not mc.port_free(port): raise ValueError('Minecraft port is occupied')

app=FastAPI(docs_url=None,redoc_url=None,openapi_url=None)
executor=concurrent.futures.ThreadPoolExecutor(max_workers=1)
lock=threading.Lock(); busy=set(); jobs={}
os.umask(0o027)

@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    return JSONResponse(status_code=422,content={'detail':'Invalid request'})

def config(): return json.loads(CONFIG.read_text())
def atomic(path, data):
    tmp=path.with_name(path.name+'.tmp')
    with tmp.open('w') as f: json.dump(data,f)
    os.chmod(tmp,0o640); os.replace(tmp,path)

def unit(slot, build=False): return f'adaptive-{"build" if build else "run"}@{slot}.service'
def ctl(action, slot, build=False):
    if slot not in SLOTS or action not in ('start','stop','restart') or (build and action!='start'): raise ValueError('Invalid operation')
    subprocess.run(['/usr/bin/sudo','-n','/usr/bin/systemctl',action,unit(slot,build)],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=660 if build else 60)

def active(slot):
    return subprocess.run(['/usr/bin/systemctl','is-active','--quiet',unit(slot)],timeout=5).returncode==0

def healthy(slot,cfg,stabilize=False):
    until=time.monotonic()+(90 if slot=='minecraft' else 30) if stabilize else time.monotonic()+3
    stable=None
    while True:
        try:
            good=active(slot)
            if good and slot=='website':
                conn=http.client.HTTPConnection('127.0.0.1',cfg[slot]['port'],timeout=2)
                try: conn.request('GET',cfg[slot]['health_path']); good=200<=conn.getresponse().status<400
                finally: conn.close()
            if good and slot=='minecraft':
                current=current_mc_request()
                if current is None: return False
                with socket.create_connection(('127.0.0.1',mc.selected_port(current,cfg[slot])),timeout=2): pass
            if good:
                if not stabilize: return True
                if stable is None: stable=time.monotonic()
                if time.monotonic()-stable>=5: return True
            else: stable=None
        except (OSError,http.client.HTTPException,subprocess.TimeoutExpired): stable=None
        if time.monotonic()>=until: return False
        time.sleep(1)

def read_result(slot):
    fd=os.open(WORK/slot/'result.json',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode): raise ValueError('Bad result')
        data=json.loads(f.read(32768))
    if not data.get('ok') or not isinstance(data.get('release'),str) or not HEX.fullmatch(data['release']): raise ValueError('Invalid build result')
    return data

def update(jid, **kwargs):
    with lock:
        jobs[jid].update(kwargs); atomic(JOBS/(jid+'.json'),jobs[jid])

def event(jid,name,status):
    with lock:
        jobs[jid]['steps'].append({'name':name,'status':status}); atomic(JOBS/(jid+'.json'),jobs[jid])

def execute(jid,slot,action,req):
    start=time.monotonic(); current=CONTROL/slot/'active.json'; request=CONTROL/slot/'request.json'; previous=None; touched=False; was_active=False
    try:
        update(jid,status='running'); cfg=config()
        if action=='deploy':
            authorize(req,cfg)
            if slot=='minecraft': check_mc_port(req,cfg)
            previous=json.loads(current.read_text()) if current.exists() else None
            atomic(request,req.model_dump()); event(jid,'Inspect server and resolve target','executed')
            if slot=='minecraft' and req.minecraft_version:
                _, major=mc.server_metadata(req.minecraft_version)
                _, installed=ensure_java(cfg[slot],major)
                event(jid,f'Java {major}','executed' if installed else 'skipped')
            ctl('start',slot,True); result=read_result(slot)
            # Only fixed step labels are exposed; worker output is not trusted by the API.
            allowed={'checkout','dependencies','build','resolve Git revision','verified Minecraft artifact','EULA','runtime: Java'}
            for item in result.get('steps',[])[:12]:
                if not isinstance(item,dict): continue
                name=item.get('name',''); status=item.get('status')
                if isinstance(name,str) and name.startswith('runtime: '): name='Verify runtime'
                elif name not in allowed: continue
                if status in ('executed','skipped','verified'): event(jid,name,status)
            target={'release':result['release'],'request':req.model_dump()}
            is_active=active(slot); was_active=is_active; matches=target==previous
            action_needed=activation_plan(config_matches=matches,active=is_active,healthy=healthy(slot,cfg) if is_active and matches else False)
            event(jid,'systemd configuration', 'skipped' if matches else 'executed')
            if action_needed!='skip':
                if slot=='minecraft': check_mc_port(req,cfg)
                touched=True; atomic(current,target); ctl(action_needed,slot)
                event(jid,'Activate service','executed')
                if not healthy(slot,cfg,True): raise RuntimeError('Health check failed')
            else: event(jid,'Activate service','skipped')
            event(jid,'Health check','verified')
        else:
            if action=='start' and not current.exists(): raise ValueError('Deploy first')
            if action=='start' and not cfg[slot].get('enabled'): raise ValueError('Slot disabled')
            if slot=='minecraft' and action=='start': check_mc_port(current_mc_request(),cfg)
            ctl(action,slot); event(jid,action,'executed')
            if action=='start' and not healthy(slot,cfg,True):
                ctl('stop',slot); raise RuntimeError('Health check failed')
        update(jid,status='succeeded')
    except Exception as exc:
        if touched:
            try:
                ctl('stop',slot)
                if previous is None: current.unlink(missing_ok=True)
                else:
                    atomic(current,previous)
                    if was_active:
                        ctl('start',slot)
                        if not healthy(slot,config(),True): raise RuntimeError('Rollback health failed')
                event(jid,'Restore previous release','executed')
            except Exception: event(jid,'Restore previous release','failed')
        update(jid,status='failed',error=type(exc).__name__+'; inspect local systemd journal')
    finally:
        if action=='deploy': request.unlink(missing_ok=True)
        update(jid,duration_seconds=round(time.monotonic()-start,2))
        with lock: busy.discard(slot)

def enqueue(slot,action,req=None):
    if slot not in SLOTS: raise HTTPException(404,'Unknown service')
    with lock:
        if slot in busy: raise HTTPException(409,'Operation already in progress')
        if len(jobs)>=200:
            for k in list(jobs):
                if jobs[k]['status'] in ('succeeded','failed','interrupted'):
                    del jobs[k]; (JOBS/(k+'.json')).unlink(missing_ok=True); break
        jid=uuid.uuid4().hex; busy.add(slot)
        jobs[jid]={'id':jid,'slot':slot,'action':action,'status':'queued','steps':[],'created_at':time.time()}; atomic(JOBS/(jid+'.json'),jobs[jid])
        executor.submit(execute,jid,slot,action,req)
    return {'id':jid}

@app.on_event('startup')
def recover_jobs():
    for p in sorted(JOBS.glob('*.json'),key=lambda p:p.stat().st_mtime)[-200:]:
        try:
            j=json.loads(p.read_text())
            if j['status'] in ('queued','running'): j['status']='interrupted'; atomic(p,j)
            jobs[j['id']]=j
        except (OSError,ValueError,KeyError): continue

@app.get('/services')
def services():
    cfg=config(); result=[]
    for slot in SLOTS:
        c=cfg[slot]; p=CONTROL/slot/'active.json'; release=None
        if p.exists(): release=json.loads(p.read_text()).get('release')
        port=c.get('port'); version=None
        if slot=='minecraft' and p.exists():
            req=current_mc_request(); port=mc.selected_port(req,c); version=req.minecraft_version
        result.append({'slot':slot,'enabled':c['enabled'],'repos':c.get('repos',[]),'env_keys':c.get('env_keys',[]),'port':port,'minecraft_version':version,'release':release,'active':active(slot)})
    return result

@app.get('/minecraft/options')
def minecraft_options():
    cfg=config()['minecraft']
    if not cfg.get('enabled'): raise HTTPException(403,'Minecraft disabled')
    current=current_mc_request()
    current_port=mc.selected_port(current,cfg) if current else None
    running=active('minecraft')
    try:
        return {'versions':[v['id'] for v in mc.versions()], 'ports':[p for p in mc.port_range(cfg) if p not in instances.reserved_ports() and ((running and p==current_port) or mc.port_free(p))]}
    except (OSError,ValueError,KeyError):
        raise HTTPException(503,'Minecraft metadata unavailable or configuration invalid')

@app.get('/jobs')
def list_jobs():
    with lock: return list(reversed(list(jobs.values())))[:50]

@app.post('/deploy',status_code=202)
def deploy(req:Deploy):
    try:
        cfg=config(); authorize(req,cfg)
        if req.slot=='minecraft':
            if req.minecraft_version is None: raise ValueError('Select a Minecraft version')
            check_mc_port(req,cfg)
    except ValueError as e: raise HTTPException(400,str(e))
    return enqueue(req.slot,'deploy',req)

@app.post('/services/{slot}/{action}',status_code=202)
def service_action(slot:str,action:str):
    if action not in ('start','stop'): raise HTTPException(404,'Unknown action')
    return enqueue(slot,action)

instances.install_routes(app,executor)
