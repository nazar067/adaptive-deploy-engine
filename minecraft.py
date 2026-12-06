"""Vanilla metadata, verified downloads and local port policy."""
import hashlib
import json
import re
import socket
import subprocess
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

MANIFEST = 'https://piston-meta.mojang.com/mc/game/version_manifest_v2.json'
HOSTS = {'piston-meta.mojang.com', 'piston-data.mojang.com', 'launchermeta.mojang.com', 'launcher.mojang.com'}
MAX_METADATA = 8 * 1024 * 1024
MAX_JAR = 256 * 1024 * 1024

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

def open_mojang(url):
    p = urlsplit(url)
    if p.scheme != 'https' or p.hostname not in HOSTS or p.username or p.password or p.port not in (None, 443):
        raise ValueError('Unapproved Mojang URL')
    return OPENER.open(urllib.request.Request(url, headers={'User-Agent':'AdaptiveDeploy/0.2'}), timeout=12)

def metadata(url, sha1=None):
    with open_mojang(url) as response:
        raw = response.read(MAX_METADATA + 1)
    if len(raw) > MAX_METADATA or (sha1 and hashlib.sha1(raw).hexdigest() != sha1):
        raise ValueError('Invalid Mojang metadata')
    return json.loads(raw)

def versions():
    return [v for v in metadata(MANIFEST)['versions'] if v['type'] == 'release']

def server_metadata(version):
    selected = next((v for v in versions() if v['id'] == version), None)
    if not selected:
        raise ValueError('Unknown Minecraft release')
    data = metadata(selected['url'], selected['sha1'])
    artifact = data.get('downloads', {}).get('server')
    if not artifact:
        raise ValueError('No dedicated server for this release')
    if not re.fullmatch(r'[0-9a-f]{40}', artifact['sha1']) or not 0 < artifact['size'] <= MAX_JAR:
        raise ValueError('Invalid artifact metadata')
    return artifact, data.get('javaVersion', {}).get('majorVersion', 8)

def verified_jar(path, artifact):
    return path.is_file() and path.stat().st_size == artifact['size'] and hash_file(path, 'sha1') == artifact['sha1']

def hash_file(path, algorithm='sha256'):
    with path.open('rb') as f:
        return hashlib.file_digest(f, algorithm).hexdigest()

def download_jar(path, artifact):
    with open_mojang(artifact['url']) as response, path.open('xb') as f:
        total = 0
        while chunk := response.read(1024 * 1024):
            total += len(chunk)
            if total > artifact['size']:
                raise ValueError('Artifact too large')
            f.write(chunk)
    if not verified_jar(path, artifact):
        raise ValueError('Artifact checksum mismatch')

def port_range(cfg):
    start = cfg.get('port_min', cfg.get('port', 25565))
    end = cfg.get('port_max', start)
    if type(start) is not int or type(end) is not int or not 1024 <= start <= end <= 65535 or end-start > 100:
        raise ValueError('Invalid Minecraft port range')
    return range(start, end+1)

def selected_port(req, cfg):
    port = req.port if req.port is not None else cfg.get('port', 25565)
    if port not in port_range(cfg):
        raise ValueError('Port outside approved range')
    return port

def port_free(port):
    sockets = []
    try:
        for family, address in [(socket.AF_INET, ('0.0.0.0',port)), (socket.AF_INET6, ('::',port))]:
            try:
                s = socket.socket(family, socket.SOCK_STREAM)
            except OSError as e:
                if family == socket.AF_INET6 and e.errno in (97, 93):
                    continue
                return False
            sockets.append(s)
            if family == socket.AF_INET6:
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s.bind(address)
        return True
    except OSError:
        return False
    finally:
        for s in sockets: s.close()

def java_path(cfg, major):
    configured = cfg.get('java_paths', {}).get(str(major))
    if not configured or not Path(configured).is_absolute():
        raise ValueError(f'Java {major} not configured')
    return configured

def verify_java(java, major):
    result = subprocess.run([java, '-version'], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, timeout=10, check=True)
    match = re.search(r'version "(?:1\.)?(\d+)', result.stdout)
    if not match or int(match.group(1)) != major:
        raise ValueError(f'Configured Java is not version {major}')

def update_properties(path, port, bind):
    if bind not in ('127.0.0.1', '0.0.0.0'):
        raise ValueError('Unsupported bind address')
    # Keep other properties; replace the two values owned by AdaptiveDeploy.
    lines = path.read_text().splitlines() if path.exists() else []
    lines = [line for line in lines if not re.match(r'^\s*server-(?:ip|port)(?:\s*[:=]|\s+|$)',line)]
    tmp = path.with_name(path.name + '.adaptive-tmp')
    tmp.unlink(missing_ok=True)
    with tmp.open('x') as f:
        f.write('\n'.join(lines + [f'server-ip={bind}', f'server-port={port}'])+'\n')
    tmp.replace(path)
