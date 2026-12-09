"""Bounded local clamd scans and a private, versioned cache of clean results.
The official clamdscan client streams file contents over a local Unix socket.
Uploaded code is never executed or sent to a remote service.
"""
import concurrent.futures
import contextlib
import hashlib
import os
import re
import socket
import sqlite3
import stat
import subprocess
import time
from pathlib import Path

SOCKET = Path('/run/clamav/clamd.ctl')
CONFIG = Path('/etc/clamav/clamd.conf')
DATABASES = Path('/var/lib/clamav')
CACHE = Path('/var/lib/adaptive-engine/jobs/antivirus-cache.sqlite3')
POLICY = 'adaptive-clamd-v3-stream'
CACHE_TTL = 24 * 3600
CACHE_LIMIT = 10000
THREADS = 4
SCAN_TIMEOUT = 330
BATCH_TIMEOUT = 1200
MAX_REPLY = 4096
# Explicit, fail-closed settings in the administrator's daemon configuration.
REQUIRED = {'LocalSocket':str(SOCKET), 'ScanArchive':'yes', 'HeuristicAlerts':'yes',
            'AlertEncrypted':'yes', 'AlertExceedsMax':'yes', 'MaxScanTime':'300000',
            'MaxFileSize':'256M', 'MaxScanSize':'512M', 'StreamMaxLength':'256M', 'MaxFiles':'40000',
            'MaxRecursion':'32', 'FailIfCvdOlderThan':'7', 'MaxThreads':'4', 'MaxQueue':'16',
            'DatabaseDirectory':str(DATABASES), 'SelfCheck':'60', 'EnableVersionCommand':'yes'}

class AntivirusError(ValueError):
    pass


def command(name, timeout=5):
    """Read daemon status over the local socket; file scans use clamdscan."""
    if name not in (b'PING', b'VERSION'):raise ValueError('Unsupported status command')
    deadline=time.monotonic()+timeout
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
            s.settimeout(timeout);s.connect(str(SOCKET));s.sendall(b'z'+name+b'\0')
            reply=b''
            while b'\0' not in reply:
                remaining=deadline-time.monotonic()
                if remaining<=0:raise TimeoutError()
                s.settimeout(remaining)
                chunk=s.recv(MAX_REPLY+1-len(reply))
                if not chunk:raise OSError('incomplete reply')
                reply+=chunk
                if len(reply)>MAX_REPLY:raise OSError('oversized reply')
            if not reply.endswith(b'\0') or reply.count(b'\0')!=1:raise OSError('unexpected reply')
            return reply[:-1].decode('utf-8','strict')
    except (OSError,UnicodeError):
        raise AntivirusError('ClamAV недоступний або перевищив час очікування. Перевірте clamav-daemon та права Unix-сокета.') from None


def generation():
    """Validate loaded database age; fingerprint policy, daemon invocation and on-disk databases."""
    try:
        config=CONFIG.read_bytes()
        settings={}
        for line in config.decode().splitlines():
            line=line.strip()
            if not line or line.startswith('#'):continue
            parts=line.split(None,1)
            if len(parts)==2:settings.setdefault(parts[0],[]).append(parts[1].strip())
        for key,value in REQUIRED.items():
            if settings.get(key)!=[value]:
                raise AntivirusError(f'Некоректна політика ClamAV: {key}. Застосуйте ops/configure-clamav.sh.')
        if 'TCPSocket' in settings:raise AntivirusError('ClamAV повинен використовувати лише локальний Unix-сокет.')
        # Do not reuse clean results across daemon restarts or a policy edit.
        info=subprocess.run(['/usr/bin/systemctl','show','clamav-daemon.service','-p','InvocationID','-p','ExecMainStartTimestampMonotonic'],
            env={'PATH':'/usr/bin:/bin','LANG':'C','HOME':'/tmp'},capture_output=True,timeout=5,check=True)
        unit=dict(line.split('=',1) for line in info.stdout.decode().splitlines() if '=' in line)
        invocation=unit.get('InvocationID','')
        if not re.fullmatch(r'[a-f0-9]{32}',invocation) or invocation=='0'*32:raise OSError('no active invocation')
        started=int(unit.get('ExecMainStartTimestampMonotonic','0'))/1_000_000
        if started<=0:raise OSError('daemon not started')
        started_at=time.time()-time.monotonic()+started
        if CONFIG.stat().st_mtime>started_at+2:
            raise AntivirusError('Конфігурація ClamAV змінена. Перезапустіть clamav-daemon перед перевіркою.')
        version=command(b'VERSION')
        match=re.fullmatch(r'ClamAV [^/\r\n]+/(\d+)/(.+)',version)
        if not match:raise AntivirusError('ClamAV не повідомив версію завантажених антивірусних баз.')
        # VERSION reports a ctime-style database creation timestamp in local time.
        age=time.time()-time.mktime(time.strptime(match[2],'%a %b %d %H:%M:%S %Y'))
        if age>7*86400 or age < -86400:raise AntivirusError('Антивірусні бази ClamAV застаріли або мають некоректну дату. Оновіть freshclam.')
        # Check the daily database on disk against the version actually loaded by clamd.
        # Refuse during a daily update rather than cache a result under the wrong generation.
        daily=[];db=[];cacheable=True
        for p in sorted(DATABASES.iterdir()):
            if p.name.startswith('.') or p.name in ('freshclam.dat','mirrors.dat'):continue
            s=p.stat()
            if not stat.S_ISREG(s.st_mode):continue
            db.append((p.name,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns))
            if p.name in ('daily.cvd','daily.cld'):
                with p.open('rb') as f:header=f.read(512)
                fields=header.split(b':')
                if len(fields)<3 or fields[0]!=b'ClamAV-VDB':raise OSError('invalid daily database header')
                daily.append(fields[2].decode())
            elif p.name not in ('daily.cvd.sign','daily.cld.sign') and max(s.st_mtime,s.st_ctime)>started_at+2:
                # VERSION identifies the daily database, not every custom or main
                # database. If any other database changes during this invocation,
                # keep scanning but don't reuse/cache results until daemon restart.
                cacheable=False
        if daily!=[match[1]]:raise AntivirusError('ClamAV оновлює бази. Повторіть перевірку після їх завантаження демоном.')
        fingerprint=hashlib.sha256(repr((POLICY,invocation,version,hashlib.sha256(config).hexdigest(),db)).encode()).hexdigest()
        return fingerprint,cacheable
    except AntivirusError:raise
    except (OSError,UnicodeError,ValueError,OverflowError,subprocess.SubprocessError):
        raise AntivirusError('Не вдалося перевірити стан або актуальність ClamAV. Перевірте службу та бази.') from None


def clean_cache(generation_id, hashes):
    """Cache failure only disables the optimization. Never treat a database error as clean."""
    try:
        with contextlib.closing(sqlite3.connect(CACHE,timeout=2)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS clean (digest TEXT NOT NULL, generation TEXT NOT NULL, checked REAL NOT NULL, PRIMARY KEY(digest,generation))')
            db.execute('DELETE FROM clean WHERE generation != ? OR checked < ?', (generation_id,time.time()-CACHE_TTL))
            return {digest for digest in hashes if db.execute('SELECT 1 FROM clean WHERE digest=? AND generation=? AND checked>=? AND checked<=?',(digest,generation_id,time.time()-CACHE_TTL,time.time())).fetchone()}
    except (sqlite3.Error,OSError):return set()


def store_clean(generation_id, hashes):
    try:
        with contextlib.closing(sqlite3.connect(CACHE,timeout=2)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS clean (digest TEXT NOT NULL, generation TEXT NOT NULL, checked REAL NOT NULL, PRIMARY KEY(digest,generation))')
            db.executemany('INSERT OR REPLACE INTO clean VALUES (?,?,?)',((h,generation_id,time.time()) for h in hashes))
            db.execute('DELETE FROM clean WHERE rowid IN (SELECT rowid FROM clean ORDER BY checked DESC LIMIT -1 OFFSET ?)',(CACHE_LIMIT,))
    except (sqlite3.Error,OSError):pass


def digest_file(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()


def scan_file(path, digest, deadline):
    """Use the official client for a single private, Engine-owned upload."""
    path=path.absolute(); name=path.name[:130]
    remaining=deadline-time.monotonic()
    if remaining<=0:raise AntivirusError('Перевищено загальний час антивірусної перевірки збірки.')
    def fingerprint(st):return (st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns)
    try:
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,'rb') as f:
            info=os.fstat(f.fileno())
            if not stat.S_ISREG(info.st_mode):raise AntivirusError('Некоректний файл для перевірки.')
            if hashlib.file_digest(f,'sha256').hexdigest()!=digest or fingerprint(path.lstat())!=fingerprint(info):
                raise AntivirusError('Файл змінився під час перевірки.')
            remaining=deadline-time.monotonic()
            if remaining<=0:raise AntivirusError('Перевищено загальний час антивірусної перевірки збірки.')
            result=subprocess.run(
                ['/usr/bin/clamdscan',f'--config-file={CONFIG}','--stream','--no-summary',str(path)],
                env={'PATH':'/usr/bin:/bin','LANG':'C','HOME':'/tmp'},
                stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                timeout=min(remaining,SCAN_TIMEOUT),check=False)
            if fingerprint(path.lstat())!=fingerprint(info) or fingerprint(os.fstat(f.fileno()))!=fingerprint(info):
                raise AntivirusError('Файл змінився під час перевірки.')
    except subprocess.TimeoutExpired:
        raise AntivirusError(f'{name}: перевищено час очікування ClamAV. Файл заблоковано.') from None
    except OSError:
        raise AntivirusError(f'{name}: ClamAV або файл недоступний. Файл заблоковано.') from None
    lines=[line for line in result.stdout.decode('utf-8','replace').splitlines() if line.strip()]
    prefix=str(path)+': '
    if result.returncode==0 and lines==[prefix+'OK'] and not result.stderr.strip():return
    for line in lines:
        if line.startswith(prefix) and line.endswith(' FOUND'):
            sig=line[len(prefix):-len(' FOUND')][:120]
            sig=''.join(c if c.isprintable() else '?' for c in sig)
            if sig.startswith('Heuristics.Limits.Exceeded'):
                reason='перевищено час сканування' if 'MaxScanTime' in sig else 'перевищено ліміт сканування'
                raise AntivirusError(f'{name}: {reason} ({sig}). Перевірку не завершено; файл заблоковано.')
            raise AntivirusError(f'{name}: ClamAV виявив загрозу ({sig}). Файл заблоковано.')
    # Never accept a missing, malformed, contradictory or incomplete result.
    details=[line[len(prefix):] if line.startswith(prefix) else line for line in lines]
    details+=result.stderr.decode('utf-8','replace').splitlines()
    detail=' '.join(details).replace(str(path),name)[:100]
    detail=''.join(c if c.isprintable() else '?' for c in detail) or 'відсутня відповідь'
    raise AntivirusError(f'{name}: ClamAV не завершив перевірку (код {result.returncode}): {detail}. Файл заблоковано.')


def scan_files(files, progress=None):
    """Run at most four concurrent scans; cache only after a fully clean, stable batch."""
    start=time.monotonic();deadline=start+BATCH_TIMEOUT
    gen,cacheable=generation()
    unique={}
    for path in files:
        digest=digest_file(path)
        unique.setdefault(digest,[]).append(path)
    cached=clean_cache(gen,unique) if cacheable else set()
    hits=sum(len(unique[h]) for h in cached);done=hits
    if progress:progress(done,len(files),hits)
    pending={h:paths[0] for h,paths in unique.items() if h not in cached}
    with concurrent.futures.ThreadPoolExecutor(max_workers=THREADS) as pool:
        tasks={pool.submit(scan_file,path,h,deadline):h for h,path in pending.items()}
        try:
            for task in concurrent.futures.as_completed(tasks):
                task.result();done+=len(unique[tasks[task]])
                if progress:progress(done,len(files),hits)
        except BaseException:
            for task in tasks:task.cancel()
            raise
    if generation()!=(gen,cacheable):raise AntivirusError('Бази або політика ClamAV змінилися під час сканування. Повторіть розгортання.')
    if cacheable:store_clean(gen,pending)
    return hits
