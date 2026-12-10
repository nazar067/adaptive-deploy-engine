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
import tempfile
import time
import uuid
from pathlib import Path
from typing import Literal
from fastapi import APIRouter, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from pydantic import ValidationError
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator
from model import CONFIG, CONTROL, WORK
import minecraft as mc
import mc_catalog as catalog
from mc_runtime import ensure_java
import mc_console
import mc_settings
import mc_mods
import mc_upload

SLOTS = tuple(f'minecraft-{i:02d}' for i in range(1,11))
router = APIRouter(prefix='/minecraft/instances')
lock = threading.RLock()
working = set()
mod_downloads = set()
upload_lock = threading.Lock()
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
    memory_mb: int = Field(default=2048,ge=512,le=16384)
    mods: list[Reference] = Field(default_factory=list,max_length=100)
    pack: Reference|None=None
    custom_upload: bool=False
    accept_eula: bool
    white_list: bool|None=None  # Preserve older specs; new UI explicitly chooses.
    @model_validator(mode='after')
    def valid(self):
        if not self.accept_eula:raise ValueError('Accept Minecraft EULA')
        if self.loader=='vanilla' and (self.mods or self.pack or self.loader_version or self.custom_upload):raise ValueError('Vanilla cannot install mods')
        if self.loader=='neoforge' and not (self.pack or self.custom_upload):raise ValueError('NeoForge requires a published modpack or uploaded mods')
        if self.custom_upload and (self.mods or self.pack or not self.loader_version):raise ValueError('Select a loader version and uploaded mods only')
        if self.loader!='vanilla' and not self.pack and not self.loader_version:raise ValueError('Select loader version')
        if self.pack and (self.mods or self.loader_version):raise ValueError('Pack determines loader version and mod list')
        return self

class Confirm(BaseModel):
    model_config=ConfigDict(extra='forbid')
    name:str|None=Field(default=None,max_length=64)

def cfg():return json.loads(CONFIG.read_text())['minecraft']
def max_heap(c):return catalog.bounded_setting(c,'max_heap_mb',4096,1024,16384)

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

def replace_last_step(slot,label,status):
    with lock:
        r=record(slot);r['steps'][-1]={'name':label,'status':status};atomic(CONTROL/slot/'instance.json',r)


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


def recent_start_logs(slot,since):
    try:lines=admin_helper('logs',slot,since//1000)
    except (ValueError,OSError):return []
    return [x['message'] for x in lines if isinstance(x,dict) and isinstance(x.get('message'),str) and x.get('time',0)>=since]


def startup_diagnostic(slot,since,spec):
    messages=recent_start_logs(slot,since)
    text='\n'.join(messages)
    patterns=[(r'(?i)outofmemoryerror|could not reserve enough space|oom.kill|out of memory','Недостатньо RAM для запуску. Перевірте Java heap і ліміт systemd.'),
              (r'(?i)incompatible mods|mod resolution encountered|modloadingexception|missingmodsexception|wrongminecraftversionexception|duplicate mod|missing (?:mandatory |required )?dependenc|requires (?:version|minecraft|fabric|forge|neoforge)|mod .* requires|mod .*needs|unsupportedclassversionerror|wrong minecraft version|is not a valid mod file|missing language provider|requires .* currently|requires .* but','Несумісні моди або відсутні залежності. Перевірте версії Minecraft, завантажувача, Java та всіх модів.'),
              (r'(?i)failed to load mods|failed to start the minecraft server|exception in server tick loop|invalid dist|client.only','Помилка запуску модів. Перевірте залежності та чи всі моди підтримують сервер.')]
    for pattern,message in patterns:
        match=re.search(pattern,text)
        if match:
            # Keep the loader's short diagnostic line, not arbitrary stack dumps.
            line=next((x.strip() for x in text.splitlines() if re.search(pattern,x)), '')
            return f'{message} {line[:140]}'
    return f'Сервер не запустився. Обрано Minecraft {spec.version}, {spec.loader} {spec.loader_version or ""}. Перевірте вкладку «Консоль», сумісність модів та RAM.'


def check_ready(slot,port,require_done_since=None):
    deadline=time.monotonic()+catalog.bounded_setting(cfg(),'startup_timeout_seconds',180,60,900); stable=None; done=require_done_since is None; next_logs=0
    while time.monotonic()<deadline:
        if require_done_since is not None and time.monotonic()>=next_logs:
            messages=recent_start_logs(slot,require_done_since)
            next_logs=time.monotonic()+4
            if any('Scheduled restart job' in m or 'Main process exited, code=exited, status=' in m or 'Failed with result' in m for m in messages):
                raise ValueError('Minecraft process failed during startup')
            done=done or any('Done (' in m and 'For help' in m for m in messages)
        try:
            if active(slot):
                with socket.create_connection(('127.0.0.1',port),timeout=2):pass
                if stable is None:stable=time.monotonic()
                if done and time.monotonic()-stable>=5:return
            else:
                stable=None
                if require_done_since is not None and state(slot) in ('failed','inactive'):break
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
            shutil.rmtree(p/'uploads',ignore_errors=True)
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
            if spec.custom_upload:
                uploads=p/'uploads'
                warnings=[]
                update(slot,compatibility_warnings=[])
                step(slot,'Перевірка структури JAR та метаданих','running')
                try:
                    mc_upload.validate_directory(uploads,spec,warnings=warnings)
                except OSError:raise mc_upload.UploadError('Завантажені моди відсутні або недоступні.') from None
                update(slot,compatibility_warnings=warnings)
                replace_last_step(slot,'Перевірка структури JAR та метаданих','verified')
                step(slot,'Антивірусна перевірка ClamAV','running')
                def progress(done,total,hits):
                    replace_last_step(slot,f'ClamAV: {done}/{total} модів (кеш: {hits})','running')
                hits=mc_upload.scan_directory(uploads,progress)
                replace_last_step(slot,f'Антивірусна перевірка ClamAV (кеш: {hits})','verified')
            # The payload is Engine-owned, read-only to the workload UID.
            shutil.rmtree(p/'payload',ignore_errors=True)
            (p/'payload').mkdir(mode=0o750)
            artifact,major=mc.server_metadata(spec.version)
            step(slot,'Resolve Minecraft version','verified')
            _,installed=ensure_java(c,major)
            step(slot,f'Java {major}','executed' if installed else 'skipped')
            plan=catalog.prepare(spec,p/'payload',c)
            if plan['java_major']!=major:raise ValueError('Minecraft metadata changed; retry')
            step(slot,'Prepare scanned uploaded mods' if spec.custom_upload else 'Download verified provider files','executed')
            atomic(p/'plan.json',{'id':r['id'],'spec':spec.model_dump(),'plan':plan},0o640)
            try:
                ctl(slot,'build','start');read_result(slot)
            except (subprocess.SubprocessError,OSError,ValueError):
                if spec.loader=='forge' and catalog.legacy_forge(spec.version):
                    raise ValueError(f'Не вдалося встановити старий Forge. Спробуйте новіший реліз Forge для Minecraft {spec.version}; перевірте журнал {unit(slot,"build")}') from None
                raise ValueError(f'Build failed; inspect journal for {unit(slot,"build")}') from None
            step(slot,'Install Minecraft and loader','executed')
            atomic(p/'launch.json',{'id':r['id'],'spec':spec.model_dump(),'plan':plan},0o640)
            update(slot,ready=True,loader_version=plan['loader_version'],java_major=major)
            shutil.rmtree(p/'payload');(p/'plan.json').unlink(missing_ok=True)
            shutil.rmtree(p/'uploads',ignore_errors=True)
        else:
            _,installed=ensure_java(c,r['java_major'])
            step(slot,f"Java {r['java_major']}",'executed' if installed else 'skipped')
            step(slot,'Download and installation','skipped')
        if not mc.port_free(spec.port):raise ValueError('Port became occupied')
        launch_since=int(time.time()*1000)
        detailed_start=spec.custom_upload or (spec.loader=='forge' and catalog.legacy_forge(spec.version))
        try:
            ctl(slot,'run','start')
            if detailed_start:check_ready(slot,spec.port,launch_since)
            else:check_ready(slot,spec.port)
        except Exception:
            diagnostic=startup_diagnostic(slot,launch_since,spec) if detailed_start else None
            ctl(slot,'run','stop')
            if diagnostic:raise ValueError(diagnostic) from None
            raise
        try:sync_firewall(slot,r,'add')
        except Exception:
            ctl(slot,'run','stop');raise
        step(slot,'Health check','verified');update(slot,status='succeeded')
    except Exception as e:
        # Only known application errors go to browser; other errors are classified, not echoed.
        log.warning('Minecraft %s %s failed: %s',slot,action,type(e).__name__)
        msg=str(e) if isinstance(e,(catalog.CatalogError,mc_upload.UploadError)) or type(e) is ValueError else ('Minecraft disabled' if isinstance(e,HTTPException) else f'{type(e).__name__}; inspect local systemd journal')
        # json decoder errors are subclasses, not returned verbatim.
        current=record(slot)
        if current and current.get('steps') and current['steps'][-1]['status']=='running':
            replace_last_step(slot,current['steps'][-1]['name'],'failed')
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
def loaders(version:str=Query(max_length=40),loader:Literal['fabric','forge','neoforge']='fabric'):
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
    if spec.custom_upload:raise HTTPException(400,'Use the custom mod upload endpoint')
    return create_instance(spec)

def create_instance(spec:Spec, uploads=None):
    c=enabled()
    if spec.memory_mb>max_heap(c):raise HTTPException(400,'Java heap exceeds administrator limit')
    with lock:
        if spec.port not in ports_available(c):raise HTTPException(409,'Port unavailable or reserved')
        slot=next((s for s in SLOTS if record(s) is None and (CONTROL/s).is_dir() and (WORK/s).is_dir() and state(s,'run') not in ('active','activating','deactivating') and state(s,'build') not in ('active','activating','deactivating') and state(s,'clean') not in ('active','activating','deactivating') and state(s,'settings') not in ('active','activating','deactivating')),None)
        if not slot:raise HTTPException(409,'Minecraft instance limit reached or slots not installed')
        ident=uuid.uuid4().hex
        p=CONTROL/slot
        try:
            if uploads is not None:
                if (p/'uploads').exists():raise HTTPException(409,'Upload slot requires cleanup')
                (p/'uploads').mkdir(mode=0o700)
                for file in uploads.iterdir():
                    shutil.copyfile(file,p/'uploads'/file.name)
                    (p/'uploads'/file.name).chmod(0o600)
            atomic(p/'instance.json',{'id':ident,'spec':spec.model_dump(),'ready':False,'created_at':int(time.time()),'status':'queued','steps':[],'error':None})
            queue(slot,'start')
        except Exception:
            (p/'instance.json').unlink(missing_ok=True)
            shutil.rmtree(p/'uploads',ignore_errors=True)
            raise
        return {'id':ident}


def validate_and_create(spec,files):
    c=enabled()
    if spec.memory_mb>max_heap(c):raise HTTPException(400,'Java heap exceeds administrator limit')
    if spec.loader_version not in catalog.loader_versions(spec.version,spec.loader):
        raise HTTPException(400,'Обрана версія завантажувача не підтримує цю версію Minecraft.')
    with tempfile.TemporaryDirectory(prefix='adaptive-mod-upload-') as tmp:
        root=Path(tmp)
        mc_upload.receive_files(files,root,spec)
        return create_instance(spec,root)


@router.post('/custom',status_code=202)
async def create_custom(request:Request):
    enabled()
    length=request.headers.get('content-length','')
    if not length.isascii() or not length.isdecimal() or len(length)>10:
        raise HTTPException(411,'Content-Length required')
    if not 0<int(length)<=mc_upload.MAX_REQUEST:raise HTTPException(413,'Ліміт завантаження: 512 МіБ модів.')
    if request.headers.get('content-type','').split(';',1)[0].lower()!='multipart/form-data':
        raise HTTPException(415,'Expected multipart/form-data')
    if not upload_lock.acquire(blocking=False):raise HTTPException(429,'Інше завантаження модів уже виконується.')
    try:
        async with request.form(max_files=mc_upload.MAX_FILES,max_fields=1,max_part_size=32768) as form:
            raw=form.get('spec');files=form.getlist('files')
            if not isinstance(raw,str) or not files or any(not isinstance(f,UploadFile) for f in files) or any(k not in ('spec','files') for k in form.keys()):
                raise HTTPException(400,'Потрібні параметри сервера та JAR-файли.')
            try:spec=Spec.model_validate_json(raw)
            except ValidationError:raise HTTPException(400,'Некоректні параметри сервера.') from None
            if not spec.custom_upload:raise HTTPException(400,'Select custom mod upload')
            try:return await run_in_threadpool(validate_and_create,spec,files)
            except mc_upload.UploadError as e:raise HTTPException(400,str(e)) from None
            except catalog.CatalogError as e:raise HTTPException(400,str(e)) from None
            except OSError:raise HTTPException(503,'Не вдалося підготувати моди. Перевірте диск та доступність каталогу завантажувачів.') from None
    finally:upload_lock.release()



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
