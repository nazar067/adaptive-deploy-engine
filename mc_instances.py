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
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from model import CONFIG, CONTROL, WORK
import minecraft as mc
import mc_catalog as catalog
from mc_runtime import ensure_java
import mc_console
import mc_settings
import mc_mods

SLOTS = tuple(f'minecraft-{i:02d}' for i in range(1,11))
router = APIRouter(prefix='/minecraft/instances')
lock = threading.RLock()
working = set()
mod_downloads = set()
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
    loader: Literal['vanilla','fabric','forge','neoforge']='vanilla'
    loader_version: str|None = Field(default=None,pattern=r'^[A-Za-z0-9][A-Za-z0-9._+\-]{0,99}$')
    port: int = Field(ge=1024,le=65535)
    memory_mb: int = Field(default=2048,ge=512,le=12288)
    mods: list[Reference] = Field(default_factory=list,max_length=100)
    pack: Reference|None=None
    accept_eula: bool
    white_list: bool|None=None  # Preserve older specs; new UI explicitly chooses.
    @model_validator(mode='after')
    def valid(self):
        if not self.accept_eula:raise ValueError('Accept Minecraft EULA')
        if self.loader=='vanilla' and (self.mods or self.pack or self.loader_version):raise ValueError('Vanilla cannot install mods')
        if self.loader=='neoforge' and not self.pack:raise ValueError('NeoForge requires a published modpack')
        if self.loader!='vanilla' and not self.pack and not self.loader_version:raise ValueError('Select loader version')
        if self.pack and (self.mods or self.loader_version):raise ValueError('Pack determines loader version and mod list')
        return self

class Confirm(BaseModel):
    model_config=ConfigDict(extra='forbid')
    name:str|None=Field(default=None,max_length=64)

def cfg():return json.loads(CONFIG.read_text())['minecraft']
def max_heap(c):return catalog.bounded_setting(c,'max_heap_mb',4096,1024,12288)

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
    if slot not in SLOTS or kind not in ('build','run','clean','settings'):raise ValueError('Invalid Minecraft unit')
    return f'adaptive-mc-{kind}@{slot}.service'

def state(slot,kind='run'):
    r=subprocess.run(['/usr/bin/systemctl','show','-p','ActiveState','--value',unit(slot,kind)],capture_output=True,text=True,timeout=5)
    return r.stdout.strip()

def active(slot):return state(slot)=='active'
def ctl(slot,kind,action):
    if action not in ('start','stop') or (kind!='run' and action!='start'):raise ValueError('Invalid Minecraft action')
    subprocess.run(['/usr/bin/sudo','-n','/usr/bin/systemctl',action,unit(slot,kind)],check=True,timeout=1900 if kind=='build' else (12 if kind=='settings' else 120),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

def admin_helper(*args):
    try:
        out=subprocess.run(['/usr/bin/sudo','-n','/usr/local/sbin/adaptive-mc-admin',*map(str,args)],
                           check=True,capture_output=True,timeout=45 if args[0]=='firewall' else 10)
        return json.loads(out.stdout)
    except subprocess.CalledProcessError as e:
        # Root helper emits its own bounded error; keep it in the local journal.
        detail=(e.stderr or b'').decode('utf-8','replace')[:300]
        log.warning('Minecraft admin helper %s failed: %s',args[0],repr(detail))
        raise ValueError('Minecraft admin helper failed; inspect adaptive-engine journal') from None
    except (OSError,ValueError,subprocess.SubprocessError):
        raise ValueError('Minecraft admin helper failed; inspect local UFW or systemd configuration') from None


def sync_firewall(slot,r,action):
    result=admin_helper('firewall',action,r['spec']['port'],r['id'])
    if result not in ('added','existing','external','removed','absent','disabled'):
        raise ValueError('Invalid firewall helper response')
    update(slot,firewall=result)
    step(slot,'Firewall TCP '+str(r['spec']['port'])+': '+result,
         'executed' if result in ('added','removed') else 'skipped')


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
    try:
        with mc_mods.mods_directory(WORK/slot) as fd:
            return [m.name for m in mc_mods.scan(fd)]
    except (OSError,ValueError):return []


def check_ready(slot,port):
    deadline=time.monotonic()+catalog.bounded_setting(cfg(),'startup_timeout_seconds',180,60,900); stable=None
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
            ctl(slot,'run','stop')
            sync_firewall(slot,r,'remove')
            ctl(slot,'clean','start')
            # Never recursively delete workload-owned paths as Engine/root.
            for f in ('launch.json','plan.json','settings.json'):(p/f).unlink(missing_ok=True)
            shutil.rmtree(p/'payload',ignore_errors=True)
            with lock:
                (p/'instance.json').unlink()
            return
        if action=='stop':
            ctl(slot,'run','stop');step(slot,'Stop Minecraft','executed');update(slot,status='succeeded');return
        c=enabled()
        if spec.memory_mb>max_heap(c):raise ValueError('Java heap exceeds administrator limit')
        if spec.port not in mc.port_range(c):raise ValueError('Port is outside approved range')
        if spec.port in legacy_ports() or any(s!=slot and x['spec']['port']==spec.port for s,x in records()):raise ValueError('Port is reserved')
        if active(slot):
            if r.get('ready'):
                check_ready(slot,spec.port);step(slot,'Minecraft already running','skipped')
                sync_firewall(slot,r,'add');update(slot,status='succeeded');return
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
            plan=catalog.prepare(spec,p/'payload',c)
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
        try:
            check_ready(slot,spec.port)
            sync_firewall(slot,r,'add')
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

def operation_busy(slot):
    return slot in working or any(state(slot,k) in ('active','activating','deactivating') for k in ('build','clean','settings'))


def queue(slot,action):
    if operation_busy(slot):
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
            if 'created_at' not in r:
                paths=[CONTROL/s/n for n in ('instance.json','launch.json','plan.json')]
                update(s,created_at=int(min(p.stat().st_mtime for p in paths if p.exists())))
            if r['status'] in ('queued','running'):update(s,status='interrupted',error='Engine restarted; retry the operation')

@router.get('')
def list_instances():
    with lock:
        return [dict(r,slot=s,active=active(s),mods_installed=installed_mods(s),busy=operation_busy(s)) for s,r in records()]

@router.get('/options')
def options():
    c=enabled()
    try:return {'versions':[v['id'] for v in mc.versions()],'ports':ports_available(c),'curseforge':bool(os.environ.get('CURSEFORGE_API_KEY')),'limit':len(SLOTS),'max_heap_mb':max_heap(c)}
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

@router.get('/pack-search')
def pack_search(provider:Literal['modrinth','curseforge'],q:str=Query(default='',max_length=100)):
    enabled()
    try:return catalog.pack_search(provider,q)
    except catalog.CatalogError as e:raise HTTPException(400,str(e))
    except (OSError,ValueError,KeyError,TypeError):raise HTTPException(503,'Pack catalog unavailable')

@router.get('/pack-versions')
def pack_versions(provider:Literal['modrinth','curseforge'],project:str=Query(max_length=100),index:int=Query(default=0,ge=0,le=9950)):
    enabled()
    try:return catalog.pack_versions(provider,project,index)
    except catalog.CatalogError as e:raise HTTPException(400,str(e))
    except (OSError,ValueError,KeyError,TypeError):raise HTTPException(503,'Pack versions unavailable')

@router.post('',status_code=202)
def create(spec:Spec):
    c=enabled()
    if spec.memory_mb>max_heap(c):raise HTTPException(400,'Java heap exceeds administrator limit')
    with lock:
        if spec.port not in ports_available(c):raise HTTPException(409,'Port unavailable or reserved')
        slot=next((s for s in SLOTS if record(s) is None and (CONTROL/s).is_dir() and (WORK/s).is_dir() and state(s,'run') not in ('active','activating','deactivating') and state(s,'build') not in ('active','activating','deactivating') and state(s,'clean') not in ('active','activating','deactivating') and state(s,'settings') not in ('active','activating','deactivating')),None)
        if not slot:raise HTTPException(409,'Minecraft instance limit reached or slots not installed')
        ident=uuid.uuid4().hex
        atomic(CONTROL/slot/'instance.json',{'id':ident,'spec':spec.model_dump(),'ready':False,'created_at':int(time.time()),'status':'queued','steps':[],'error':None})
        queue(slot,'start');return {'id':ident}



class ConsoleCommand(BaseModel):
    model_config=ConfigDict(extra='forbid')
    command:str=Field(min_length=1,max_length=1023)


class SettingsChange(BaseModel):
    model_config=ConfigDict(extra='forbid')
    values:dict[str,str]=Field(min_length=1,max_length=80)


def find_instance(ident):
    pair=next(((s,r) for s,r in records() if r['id']==ident),None)
    if not pair:raise HTTPException(404,'Unknown Minecraft instance')
    return pair


class ModsResponse(StreamingResponse):
    def __init__(self, iterator, release, **kwargs):
        super().__init__(iterator, **kwargs)
        self.iterator=iterator
        self.release=release

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:self.iterator.close()
            finally:self.release()


@router.get('/{ident}/mods.zip')
def download_mods(ident:str):
    with lock:
        slot,r=find_instance(ident)
        if not r.get('ready') or operation_busy(slot):
            raise HTTPException(409,'Minecraft must be deployed and idle')
        if slot in mod_downloads or len(mod_downloads)>=2:
            raise HTTPException(429,'Another mods download is in progress')
        directory=mc_mods.mods_directory(WORK/slot)
        try:fd=directory.__enter__()
        except FileNotFoundError:raise HTTPException(404,'No installed mods') from None
        except (OSError,ValueError):raise HTTPException(409,'Mods directory unavailable') from None
        try:
            mods=mc_mods.scan(fd)
            if not mods:raise HTTPException(404,'No installed mods')
            if sum(m.info.st_size for m in mods)>mc_mods.MAX_BYTES:
                raise HTTPException(413,'Mods archive exceeds 8 GiB')
        except (OSError,ValueError):
            directory.__exit__(None,None,None)
            raise HTTPException(409,'Mods directory unavailable or export limit exceeded') from None
        except BaseException:
            directory.__exit__(None,None,None)
            raise
        mod_downloads.add(slot)
    def release():
        with lock:
            try:directory.__exit__(None,None,None)
            finally:mod_downloads.discard(slot)
    return ModsResponse(mc_mods.stream_zip(fd,mods),release,media_type='application/zip',headers={
        'Content-Disposition':f'attachment; filename="{slot}-mods.zip"',
        'Cache-Control':'no-store','X-Accel-Buffering':'no','X-Content-Type-Options':'nosniff'})


@router.get('/{ident}/logs')
def console_logs(ident:str):
    with lock:
        slot,r=find_instance(ident)
        try:
            return {'lines':admin_helper('logs',slot,int(r.get('created_at',time.time())))}
        except ValueError as e:raise HTTPException(503,str(e)) from None


@router.post('/{ident}/command')
def console_command(ident:str,request:ConsoleCommand):
    with lock:
        slot,r=find_instance(ident)
        if not r.get('ready') or operation_busy(slot) or not active(slot):
            raise HTTPException(409,'Minecraft must be running and idle')
        try:mc_console.send(slot,request.command)
        except ValueError as e:raise HTTPException(400,str(e)) from None
        except OSError:raise HTTPException(409,'Console not available; restart Minecraft once after upgrade') from None
        return {'ok':True}


@router.get('/{ident}/settings')
def get_settings(ident:str):
    with lock:
        slot,r=find_instance(ident)
        if not r.get('ready'):raise HTTPException(409,'Deploy Minecraft first')
        try:
            return {'values':mc_settings.public_properties(WORK/slot), 'schema':mc_settings.schema(),
                    'whitelist':mc_settings.whitelist(WORK/slot), 'active':active(slot)}
        except (OSError,ValueError):raise HTTPException(409,'Server configuration unavailable') from None


@router.post('/{ident}/settings')
def save_settings(ident:str,request:SettingsChange):
    with lock:
        slot,r=find_instance(ident)
        if not r.get('ready') or operation_busy(slot) or state(slot) not in ('inactive','failed'):
            raise HTTPException(409,'Stop Minecraft before saving settings')
        try:mc_settings.validate(request.values)
        except ValueError as e:raise HTTPException(400,str(e)) from None
        path=CONTROL/slot/'settings.json'
        atomic(path,request.values,0o640)
        try:ctl(slot,'settings','start')
        except (OSError,subprocess.SubprocessError):raise HTTPException(500,'Settings save failed; inspect settings unit journal') from None
        finally:path.unlink(missing_ok=True)
        return {'ok':True}


@router.post('/{ident}/{action}',status_code=202)
def instance_action(ident:str,action:Literal['start','stop','delete'],confirm:Confirm|None=None):
    with lock:
        pair=next(((s,r) for s,r in records() if r['id']==ident),None)
        if not pair:raise HTTPException(404,'Unknown Minecraft instance')
        slot,r=pair
        if action=='delete' and slot in mod_downloads:raise HTTPException(409,'Wait for mods download to finish')
        if action=='delete' and (not confirm or confirm.name!=r['spec']['name']):raise HTTPException(400,'Confirm server name before deleting')
        if action=='start':enabled()
        queue(slot,action);return {'id':ident}
