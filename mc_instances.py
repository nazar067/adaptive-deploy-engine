"""Independent Minecraft instances; fixed per-instance UIDs and exact systemctl grants."""
import json
import logging
import os
import re
import shutil
import socket
import stat
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, model_validator
from model import CONFIG, CONTROL, WORK
import minecraft as mc
import mc_catalog as catalog
from mc_runtime import ensure_java

SLOTS = tuple(f'minecraft-{i:02d}' for i in range(1,11))
router = APIRouter(prefix='/minecraft/instances')
lock = threading.RLock()
working = set()
executor = None
log = logging.getLogger('adaptive.minecraft')

class Reference(BaseModel):
    model_config=ConfigDict(extra='forbid')
    provider: Literal['modrinth','curseforge']
    project_id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._+\-]{0,99}$')
    version_id: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9._+\-]{0,99}$')

class Spec(BaseModel):
    model_config=ConfigDict(extra='forbid',str_strip_whitespace=True)
    name: str = Field(min_length=1,max_length=64,pattern=r'^[^\x00-\x1f\x7f]+$')
    version: str = Field(pattern=r'^[0-9][A-Za-z0-9._-]{0,39}$')
    loader: Literal['vanilla','fabric','forge']='vanilla'
    loader_version: str|None = Field(default=None,pattern=r'^[A-Za-z0-9][A-Za-z0-9._+\-]{0,99}$')
    port: int = Field(ge=1024,le=65535)
    memory_mb: int = Field(default=2048,ge=512,le=4096)
    mods: list[Reference] = Field(default_factory=list,max_length=100)
    pack: Reference|None=None
    accept_eula: bool
    @model_validator(mode='after')
    def valid(self):
        if not self.accept_eula:raise ValueError('Accept Minecraft EULA')
        if self.loader=='vanilla' and (self.mods or self.pack or self.loader_version):raise ValueError('Vanilla cannot install mods')
        if self.loader!='vanilla' and not self.pack and not self.loader_version:raise ValueError('Select loader version')
        if self.pack and (self.mods or self.loader_version):raise ValueError('Pack determines loader version and mod list')
        return self

class Confirm(BaseModel):
    model_config=ConfigDict(extra='forbid')
    name:str|None=Field(default=None,max_length=64)

def cfg():return json.loads(CONFIG.read_text())['minecraft']
def enabled():
    c=cfg()
    if not c.get('enabled'):raise HTTPException(403,'Minecraft disabled')
    return c

def atomic(path,data,mode=0o600):
    tmp=path.with_name(path.name+'.tmp')
    with tmp.open('w') as f:json.dump(data,f,ensure_ascii=False)
    os.chmod(tmp,mode);os.replace(tmp,path)

def record(slot):
    if slot not in SLOTS:return None
    p=CONTROL/slot/'instance.json'
    try:return json.loads(p.read_text())
    except FileNotFoundError:return None

def records():
    with lock:return [(s,r) for s in SLOTS if (r:=record(s)) is not None]
def reserved_ports():return {r['spec']['port'] for _,r in records()}

def legacy_ports():
    ports=set()
    full=json.loads(CONFIG.read_text())
    if full.get('website',{}).get('port'):ports.add(full['website']['port'])
    for name in ('active.json','request.json'):
        p=CONTROL/'minecraft'/name
        try:
            data=json.loads(p.read_text()); req=data.get('request',data)
            ports.add(req.get('port') or full['minecraft'].get('port',25565))
        except FileNotFoundError:pass
    return ports

def ports_available(c):return [p for p in mc.port_range(c) if p not in reserved_ports()|legacy_ports() and mc.port_free(p)]
def unit(slot,kind):
    if slot not in SLOTS or kind not in ('build','run','clean'):raise ValueError('Invalid Minecraft unit')
    return f'adaptive-mc-{kind}@{slot}.service'

def state(slot,kind='run'):
    r=subprocess.run(['/usr/bin/systemctl','show','-p','ActiveState','--value',unit(slot,kind)],capture_output=True,text=True,timeout=5)
    return r.stdout.strip()

def active(slot):return state(slot)=='active'
def ctl(slot,kind,action):
    if action not in ('start','stop') or (kind!='run' and action!='start'):raise ValueError('Invalid Minecraft action')
    subprocess.run(['/usr/bin/sudo','-n','/usr/bin/systemctl',action,unit(slot,kind)],check=True,timeout=1900 if kind=='build' else 120,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

def update(slot,**changes):
    with lock:
        r=record(slot)
        if r is not None:r.update(changes);atomic(CONTROL/slot/'instance.json',r)

def step(slot,label,status):
    with lock:
        r=record(slot); r['steps'].append({'name':label,'status':status});atomic(CONTROL/slot/'instance.json',r)

def read_result(slot):
    # The workload owns this file; never follow symlinks, never trust arbitrary error text.
    fd=os.open(WORK/slot/'result.json',os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):raise ValueError('Invalid build result')
        data=json.loads(f.read(65536))
    if data.get('ok') is not True:raise ValueError('Minecraft build failed')
    return data

def installed_mods(slot):
    """List actual regular JARs without following workload-controlled directory symlinks."""
    flags=os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW
    try:
        fd=os.open(WORK/slot,flags)
        try:
            d=os.open('data',flags,dir_fd=fd)
            try:
                m=os.open('mods',flags,dir_fd=d)
                try:
                    with os.scandir(m) as it:
                        names=[]
                        for i,entry in enumerate(it):
                            if i>=3000:break
                            if entry.name.lower().endswith('.jar') and entry.is_file(follow_symlinks=False):names.append(entry.name[:255])
                            if len(names)>=300:break
                        return sorted(names)
                finally:os.close(m)
            finally:os.close(d)
        finally:os.close(fd)
    except OSError:return []

def check_ready(slot,port):
    deadline=time.monotonic()+180; stable=None
    while time.monotonic()<deadline:
        try:
            if active(slot):
                with socket.create_connection(('127.0.0.1',port),timeout=2):pass
                if stable is None:stable=time.monotonic()
                if time.monotonic()-stable>=5:return
            else:stable=None
        except OSError:stable=None
        time.sleep(2)
    raise ValueError('Minecraft did not open its port; inspect instance journal')

def run_job(slot,action):
    started=time.monotonic(); p=CONTROL/slot; r=record(slot); spec=Spec.model_validate(r['spec'])
    try:
        update(slot,status='running',error=None)
        if action=='delete':
            ctl(slot,'run','stop');ctl(slot,'clean','start')
            # Never recursively delete workload-owned paths as Engine/root.
            for f in ('launch.json','plan.json'):(p/f).unlink(missing_ok=True)
            shutil.rmtree(p/'payload',ignore_errors=True)
            with lock:
                (p/'instance.json').unlink()
            return
        if action=='stop':
            ctl(slot,'run','stop');step(slot,'Stop Minecraft','executed');update(slot,status='succeeded');return
        c=enabled()
        if spec.port not in mc.port_range(c):raise ValueError('Port is outside approved range')
        if spec.port in legacy_ports() or any(s!=slot and x['spec']['port']==spec.port for s,x in records()):raise ValueError('Port is reserved')
        if active(slot):
            if r.get('ready'):
                check_ready(slot,spec.port);step(slot,'Minecraft already running','skipped');update(slot,status='succeeded');return
            raise ValueError('Unexpected running Minecraft instance')
        if not mc.port_free(spec.port):raise ValueError('Port is occupied')
        if not r.get('ready'):
            # The payload is Engine-owned, read-only to the workload UID.
            shutil.rmtree(p/'payload',ignore_errors=True)
            (p/'payload').mkdir(mode=0o750)
            artifact,major=mc.server_metadata(spec.version)
            step(slot,'Resolve Minecraft version','verified')
            _,installed=ensure_java(c,major)
            step(slot,f'Java {major}','executed' if installed else 'skipped')
            plan=catalog.prepare(spec,p/'payload')
            if plan['java_major']!=major:raise ValueError('Minecraft metadata changed; retry')
            step(slot,'Download verified provider files','executed')
            atomic(p/'plan.json',{'id':r['id'],'spec':spec.model_dump(),'plan':plan},0o640)
            try:
                ctl(slot,'build','start');read_result(slot)
            except (subprocess.SubprocessError,OSError,ValueError):
                raise ValueError(f'Build failed; inspect journal for {unit(slot,"build")}') from None
            step(slot,'Install Minecraft and loader','executed')
            atomic(p/'launch.json',{'id':r['id'],'spec':spec.model_dump(),'plan':plan},0o640)
            update(slot,ready=True,loader_version=plan['loader_version'],java_major=major)
            shutil.rmtree(p/'payload');(p/'plan.json').unlink(missing_ok=True)
        else:
            _,installed=ensure_java(c,r['java_major'])
            step(slot,f"Java {r['java_major']}",'executed' if installed else 'skipped')
            step(slot,'Download and installation','skipped')
        if not mc.port_free(spec.port):raise ValueError('Port became occupied')
        ctl(slot,'run','start')
        try:check_ready(slot,spec.port)
        except Exception:
            ctl(slot,'run','stop');raise
        step(slot,'Health check','verified');update(slot,status='succeeded')
    except Exception as e:
        # Only known application errors go to browser; other errors are classified, not echoed.
        log.warning('Minecraft %s %s failed: %s',slot,action,type(e).__name__)
        msg=str(e) if isinstance(e,catalog.CatalogError) or type(e) is ValueError else ('Minecraft disabled' if isinstance(e,HTTPException) else f'{type(e).__name__}; inspect local systemd journal')
        # json decoder errors are subclasses, not returned verbatim.
        update(slot,status='failed',error=msg[:300])
    finally:
        with lock:
            if record(slot):update(slot,duration_seconds=round(time.monotonic()-started,2))
            working.discard(slot)

def queue(slot,action):
    if slot in working or state(slot,'build') in ('active','activating','deactivating') or state(slot,'clean') in ('active','activating','deactivating'):
        raise HTTPException(409,'Minecraft operation in progress')
    if executor is None:raise HTTPException(503,'Minecraft executor unavailable')
    working.add(slot);update(slot,status='queued',steps=[],error=None,action=action)
    try:executor.submit(run_job,slot,action)
    except Exception:
        working.discard(slot);update(slot,status='failed',error='Unable to queue operation');raise

def install_routes(app,shared_executor):
    global executor
    executor=shared_executor;app.include_router(router)
    @app.on_event('startup')
    def recover():
        for s,r in records():
            if r['status'] in ('queued','running'):update(s,status='interrupted',error='Engine restarted; retry the operation')

@router.get('')
def list_instances():
    with lock:
        return [dict(r,slot=s,active=active(s),mods_installed=installed_mods(s),busy=s in working or state(s,'build') in ('active','activating','deactivating') or state(s,'clean') in ('active','activating','deactivating')) for s,r in records()]

@router.get('/options')
def options():
    c=enabled()
    try:return {'versions':[v['id'] for v in mc.versions()],'ports':ports_available(c),'curseforge':bool(os.environ.get('CURSEFORGE_API_KEY')),'limit':len(SLOTS)}
    except (OSError,ValueError,KeyError):raise HTTPException(503,'Minecraft options unavailable')

@router.get('/loaders')
def loaders(version:str=Query(max_length=40),loader:Literal['fabric','forge']='fabric'):
    enabled()
    try:return catalog.loader_versions(version,loader)
    except (OSError,ValueError,KeyError,TypeError):raise HTTPException(503,'Loader catalog unavailable')

@router.get('/search')
def search(provider:Literal['modrinth','curseforge'],kind:Literal['mod','modpack'],version:str=Query(max_length=40),loader:Literal['fabric','forge']='fabric',q:str=Query(default='',max_length=100)):
    enabled()
    try:return catalog.catalog_search(provider,kind,q,version,loader)
    except catalog.CatalogError as e:raise HTTPException(400,str(e))
    except (OSError,ValueError,KeyError,TypeError):raise HTTPException(503,'Provider catalog unavailable')

@router.get('/versions')
def versions(provider:Literal['modrinth','curseforge'],kind:Literal['mod','modpack'],project:str=Query(max_length=100),version:str=Query(max_length=40),loader:Literal['fabric','forge']='fabric'):
    enabled()
    try:return catalog.project_versions(provider,project,version,loader,kind)
    except catalog.CatalogError as e:raise HTTPException(400,str(e))
    except (OSError,ValueError,KeyError,TypeError):raise HTTPException(503,'Provider versions unavailable')

@router.post('',status_code=202)
def create(spec:Spec):
    c=enabled()
    with lock:
        if spec.port not in ports_available(c):raise HTTPException(409,'Port unavailable or reserved')
        slot=next((s for s in SLOTS if record(s) is None and (CONTROL/s).is_dir() and (WORK/s).is_dir() and state(s,'run') not in ('active','activating','deactivating') and state(s,'build') not in ('active','activating','deactivating') and state(s,'clean') not in ('active','activating','deactivating')),None)
        if not slot:raise HTTPException(409,'Minecraft instance limit reached or slots not installed')
        ident=uuid.uuid4().hex
        atomic(CONTROL/slot/'instance.json',{'id':ident,'spec':spec.model_dump(),'ready':False,'status':'queued','steps':[],'error':None})
        queue(slot,'start');return {'id':ident}

@router.post('/{ident}/{action}',status_code=202)
def instance_action(ident:str,action:Literal['start','stop','delete'],confirm:Confirm|None=None):
    with lock:
        pair=next(((s,r) for s,r in records() if r['id']==ident),None)
        if not pair:raise HTTPException(404,'Unknown Minecraft instance')
        slot,r=pair
        if action=='delete' and (not confirm or confirm.name!=r['spec']['name']):raise HTTPException(400,'Confirm server name before deleting')
        if action=='start':enabled()
        queue(slot,action);return {'id':ident}
