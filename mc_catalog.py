"""Public catalog and verified payload preparation. CurseForge credentials stay in Engine."""
import hashlib
import json
import os
import re
import stat
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlencode, urlsplit
import xml.etree.ElementTree as ET
import minecraft as mc

MR = 'https://api.modrinth.com/v2'
CF = 'https://api.curseforge.com/v1'
FAB = 'https://meta.fabricmc.net/v2'
FORGE = 'https://maven.minecraftforge.net/net/minecraftforge/forge'
NEOFORGE = 'https://maven.neoforged.net/releases/net/neoforged/neoforge'
API_HOSTS = {'maven.neoforged.net', 'api.modrinth.com', 'api.curseforge.com', 'meta.fabricmc.net', 'maven.minecraftforge.net'}
CF_CDN = {'edge.forgecdn.net', 'mediafilez.forgecdn.net', 'media.forgecdn.net'}
DOWNLOAD_HOSTS = API_HOSTS | CF_CDN | {'cdn.modrinth.com'}
LIMIT = 512 * 1024**2
LOADER = {'forge': 1, 'fabric': 4, 'neoforge': 6}
TOKEN = re.compile(r'[A-Za-z0-9][A-Za-z0-9._+\-]{0,99}\Z')

class CatalogError(ValueError):
    pass

def token(s):
    if not isinstance(s,str) or not TOKEN.fullmatch(s) or '..' in s:
        raise CatalogError('Invalid catalog identifier')
    return s

def cf_id(s):
    s = str(s)
    if not re.fullmatch(r'[1-9][0-9]{0,11}',s):
        raise CatalogError('Invalid CurseForge identifier')
    return s

def open_url(url, hosts, key=None):
    # No automatic redirects, and never forward a CurseForge key outside its own hosts.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), mc.NoRedirect())
    for _ in range(4):
        p = urlsplit(url)
        if p.scheme != 'https' or p.hostname not in hosts or p.username or p.password or p.port not in (None,443):
            raise CatalogError('Unapproved provider URL')
        headers = {'User-Agent':'AdaptiveDeploy/0.3 (github.com/nazar067/adaptive-deploy-engine)'}
        if key and p.hostname in CF_CDN | {'api.curseforge.com'}:
            headers['x-api-key'] = key
        if p.hostname == 'api.curseforge.com':
            headers.update({'Accept':'application/json','User-Agent':'AdaptiveDeploy/0.4'})
        try:
            return opener.open(urllib.request.Request(url,headers=headers),timeout=15)
        except urllib.error.HTTPError as e:
            if e.code in (301,302,303,307,308) and e.headers.get('Location'):
                url = e.headers['Location']; e.close(); continue
            code=e.code; e.close()
            raise CatalogError(f'Provider HTTP {code}') from None
    raise CatalogError('Too many provider redirects')

def raw(url, key=None):
    with open_url(url,API_HOSTS,key) as r:
        data=r.read(8*1024**2+1)
    if len(data)>8*1024**2: raise CatalogError('Provider metadata too large')
    return data

def get(url,key=None): return json.loads(raw(url,key))

def cf_key():
    key=os.environ.get('CURSEFORGE_API_KEY','')
    if not key: raise CatalogError('CurseForge API key not configured')
    return key

def cf(path, params=None):
    return get(CF+path+('?' + urlencode(params, quote_via=quote) if params else ''),cf_key())['data']

# Forge's pre-Java-module installers produce a runnable JAR at the server root.
# Limit the legacy support window to release versions from 1.7.10 onwards.
def legacy_forge(game):
    if not re.fullmatch(r'1\.\d+(?:\.\d+)?',game):return False
    parts=tuple(map(int,game.split('.')))
    return (1,7,10)<=parts<(1,17)


def supported_forge_game(game):
    if not re.fullmatch(r'\d+\.\d+(?:\.\d+)?',game):return False
    return tuple(map(int,game.split('.')))>=(1,7,10)


def forge_coordinates(game):
    """Map display versions to real Maven coordinates, including old branch suffixes."""
    token(game)
    if not supported_forge_game(game):return {}
    data=ET.fromstring(raw(FORGE+'/maven-metadata.xml'))
    builds={}
    for node in reversed(data.findall('./versioning/versions/version')):
        coord=node.text or ''
        if not coord.startswith(game+'-') or not TOKEN.fullmatch(coord) or '..' in coord:continue
        version=coord[len(game)+1:]
        if legacy_forge(game):
            match=re.fullmatch(r'(\d+(?:\.\d+){2,3})(?:-'+re.escape(game)+r')?',version)
            if not match:continue
            version=match[1]
        if not TOKEN.fullmatch(version):continue
        builds.setdefault(version,[]).append(coord)
    if legacy_forge(game):
        builds=dict(sorted(builds.items(),key=lambda x:tuple(map(int,x[0].split('.'))),reverse=True))
    return builds


# Mojang's published mitigations for the older Log4j versions. The object IDs
# are SHA-1 hashes in the official download links; pin and verify the bytes.
LEGACY_LOG4J={
    'log4j2_17-111.xml':'4bb89a97a66f350bc9f73b3ca8509632682aea2e',
    'log4j2_112-116.xml':'02937d122c86ce73319ef9975b58896fc1b491d1',
}


def legacy_log4j(payload,game):
    name='log4j2_17-111.xml' if int(game.split('.')[1])<12 else 'log4j2_112-116.xml'
    sha=LEGACY_LOG4J[name]
    payload.download(f'https://launcher.mojang.com/v1/objects/{sha}/{name}',payload.root/name,
                     {'sha1':sha},hosts={'launcher.mojang.com','piston-data.mojang.com'})
    return '-Dlog4j.configurationFile='+name


def forge_installer(payload,game,version):
    builds=forge_coordinates(game)
    # Some pack manifests include the old branch suffix. Resolve it only if
    # the complete coordinate is actually present in Forge's metadata.
    candidates=builds.get(version,[])
    if not candidates and legacy_forge(game):
        candidates=[c for coords in builds.values() for c in coords if c==game+'-'+version]
    if not candidates:raise CatalogError('Forge loader is not supported for this game version')
    for coord in candidates:
        url=f'{FORGE}/{coord}/forge-{coord}-installer.jar'
        try:sha=raw(url+'.sha1').decode().strip().split()[0]
        except CatalogError as e:
            if str(e)=='Provider HTTP 404':continue
            raise
        except (UnicodeError,IndexError):raise CatalogError('Missing Forge installer checksum') from None
        if not re.fullmatch('[a-fA-F0-9]{40}',sha):raise CatalogError('Missing Forge installer checksum')
        try:payload.download(url,payload.root/'forge-installer.jar',{'sha1':sha},hosts={'maven.minecraftforge.net'})
        except CatalogError as e:
            if str(e)=='Provider HTTP 404':continue
            raise
        return coord
    raise CatalogError('Forge installer unavailable for this build; select a newer Forge release for the same Minecraft version')


def loader_versions(game, loader):
    token(game)
    if loader=='fabric':
        return [v['loader']['version'] for v in get(f'{FAB}/versions/loader/{game}') if v['loader'].get('stable')][:100]
    if loader=='forge':
        return list(forge_coordinates(game))[:100]
    if loader=='neoforge':
        parts=game.split('.')
        if len(parts) not in (2,3) or not all(p.isdigit() for p in parts):return []
        if parts[0]=='1':
            if (int(parts[1]),int(parts[2]) if len(parts)==3 else 0)<(20,2):return []
            prefix=parts[1]+'.'+(parts[2] if len(parts)==3 else '0')+'.'
        elif int(parts[0])>=26:
            prefix='.'.join(parts+(['0'] if len(parts)==2 else []))+'.'
        else:return []
        data=ET.fromstring(raw(NEOFORGE+'/maven-metadata.xml'))
        return [v.text for v in reversed(data.findall('./versioning/versions/version')) if v.text and re.fullmatch(re.escape(prefix)+r'[0-9]+(?:-beta)?',v.text)][:200]
    return []

def catalog_search(provider, kind, query, game, loader):
    token(game)
    if loader not in LOADER or kind not in ('mod','modpack'): raise CatalogError('Unsupported catalog filter')
    if provider=='modrinth':
        facets=[[f'project_type:{kind}'],[f'versions:{game}'],[f'categories:{loader}']]
        if kind=='mod': facets.append(['server_side:required','server_side:optional'])
        data=get(MR+'/search?'+urlencode({'query':query,'facets':json.dumps(facets),'limit':20}))['hits']
        return [{'id':x['project_id'],'name':x['title']} for x in data]
    if provider=='curseforge':
        data=cf('/mods/search',{'gameId':432,'classId':6 if kind=='mod' else 4471,'searchFilter':query,'gameVersion':game,'modLoaderType':LOADER[loader],'pageSize':20})
        return [{'id':str(x['id']),'name':x['name']} for x in data]
    raise CatalogError('Unknown provider')

PACK_PAGE_SIZE = 50
PACK_MAX_INDEX = 9950
GAME_RELEASE = re.compile(r'[0-9]+(?:\.[0-9]+){1,2}\Z')


def _search_words(value):
    return re.findall(r'[^\W_]+', value.casefold())


def _pack_match(row, query):
    """Score title/slug matches independently of provider search ranking."""
    words = _search_words(query)
    needle = ''.join(words)
    if not needle:
        return 0
    score = 0
    for value in (row.get('name', ''), row.get('slug', '')):
        if not isinstance(value, str):
            continue
        parts = _search_words(value)
        compact = ''.join(parts)
        if compact == needle:
            score = max(score, 4)
        elif needle in parts:
            score = max(score, 3)
        elif needle in compact:
            score = max(score, 2)
        elif all(word in parts for word in words):
            score = max(score, 1)
    return score


def _cf_pack_search(query):
    params = {'gameId': 432, 'classId': 4471, 'pageSize': 50}
    # Exact project references bypass fuzzy search. No user-supplied URL is fetched.
    if re.fullmatch(r'[1-9][0-9]{4,11}', query):
        row = cf('/mods/' + cf_id(query))
        if row.get('gameId') != 432 or row.get('classId') != 4471:
            raise CatalogError('Not a Minecraft modpack')
        return [row]
    if query.startswith('https://'):
        url = urlsplit(query)
        match = re.fullmatch(r'/minecraft/modpacks/([a-z0-9-]+)(?:/.*)?', url.path)
        if url.hostname not in ('curseforge.com', 'www.curseforge.com') or url.username or url.password or url.port not in (None, 443) or not match:
            raise CatalogError('Enter a CurseForge Minecraft modpack URL')
        slug = match.group(1)
        return [row for row in cf('/mods/search', {**params, 'slug': slug}) if row.get('slug') == slug]

    # CurseForge can tokenize acronym + number searches too broadly (e.g. ATM 10).
    # Try the compact spelling first, with the original spelling as a fallback.
    terms = [query]
    if re.fullmatch(r'[A-Za-z]{2,8}\s+[0-9]{1,4}', query):
        terms.insert(0, ''.join(query.split()))
    for term in terms:
        rows = cf('/mods/search', {**params, 'searchFilter': term,
                                  'sortField': 6, 'sortOrder': 'desc'})
        if not query:
            return rows
        matched = [row for row in rows if _pack_match(row, query)]
        if matched:
            return sorted(matched, key=lambda row: (
                _pack_match(row, query), row.get('downloadCount') or 0), reverse=True)
    return []


def pack_search(provider, query):
    """Search projects independently of the game version and loader."""
    query = query.strip()
    if provider == 'modrinth':
        rows = get(MR+'/search?'+urlencode({'query':query,'facets':json.dumps([['project_type:modpack']]),'limit':20}))['hits']
        return [{'id':x['project_id'],'name':x['title']} for x in rows]
    if provider == 'curseforge':
        rows = _cf_pack_search(query)
        return [{'id':str(x['id']),'name':x['name']} for x in rows[:20]]
    raise CatalogError('Unknown provider')


def pack_release_rows(versions, provider):
    result=[]
    for v in versions:
        if provider == 'modrinth':
            if v.get('environment') in ('client_only','singleplayer_only') or not any(f.get('filename','').lower().endswith('.mrpack') for f in v.get('files',[])):
                continue
            games=v.get('game_versions',[]); loaders=v.get('loaders',[])
            name=v.get('name') or v.get('version_number'); channel=v.get('version_type','')
        else:
            if not v.get('isAvailable') or v.get('isServerPack') or not v.get('serverPackFileId') or not v.get('downloadUrl'):
                continue
            games=loaders=v.get('gameVersions',[])
            name=v.get('displayName'); channel={1:'release',2:'beta',3:'alpha'}.get(v.get('releaseType'),'')
        games=list(dict.fromkeys(x for x in games if isinstance(x,str) and GAME_RELEASE.fullmatch(x)))
        loaders=list(dict.fromkeys(x.lower() for x in loaders if isinstance(x,str) and x.lower() in LOADER))
        compatible=[]
        for loader in loaders:
            for game in games:
                parts=tuple(int(n) for n in game.split('.'))
                if loader=='forge' and not supported_forge_game(game):continue
                if loader=='neoforge' and parts<(1,20,2):continue
                compatible.append({'loader':loader,'game':game})
        if not name or not compatible:continue
        result.append({'id':str(v['id']),'name':str(name)[:200],'compatibility':compatible,'channel':channel})
    return result


def pack_versions(provider, project, index=0):
    """Return actual project releases; UI loads further pages explicitly."""
    if not isinstance(index,int) or index < 0 or index > PACK_MAX_INDEX or index % PACK_PAGE_SIZE:
        raise CatalogError('Invalid catalog page')
    if provider == 'modrinth':
        project=token(project)
        p=get(f'{MR}/project/{project}')
        if p.get('project_type')!='modpack' or p.get('server_side')=='unsupported':
            raise CatalogError('Not a server-compatible Modrinth pack')
        rows=get(f'{MR}/project/{project}/version')
        if not isinstance(rows,list):raise CatalogError('Invalid provider versions')
        page=rows[index:index+PACK_PAGE_SIZE]; more=index+PACK_PAGE_SIZE<len(rows)
    elif provider == 'curseforge':
        project=cf_id(project)
        p=cf('/mods/'+project)
        if p.get('classId')!=4471 or p.get('gameId')!=432:
            raise CatalogError('Not a Minecraft CurseForge modpack')
        data=get(CF+f'/mods/{project}/files?'+urlencode({'index':index,'pageSize':PACK_PAGE_SIZE}),cf_key())
        page=data['data']; pagination=data['pagination']
        more=index+PACK_PAGE_SIZE<int(pagination['totalCount'])
    else:raise CatalogError('Unknown provider')
    return {'releases':pack_release_rows(page,provider),'next_index':index+PACK_PAGE_SIZE if more and index<PACK_MAX_INDEX else None}


def mr_versions(project,game,loader):
    return get(f'{MR}/project/{token(project)}/version?'+urlencode({'game_versions':json.dumps([game]),'loaders':json.dumps([loader])}))

def cf_versions(project,game,loader):
    return cf(f'/mods/{cf_id(project)}/files',{'gameVersion':game,'modLoaderType':LOADER[loader],'pageSize':50})

def project_versions(provider,project,game,loader,kind):
    token(game)
    if loader not in LOADER: raise CatalogError('Unsupported loader')
    if provider=='modrinth':
        return [{'id':v['id'],'name':v['version_number']} for v in mr_versions(project,game,loader) if v.get('version_type')=='release'][:50]
    if provider=='curseforge':
        return [{'id':str(v['id']),'name':v['displayName']} for v in cf_versions(project,game,loader) if v.get('isAvailable') and not v.get('isServerPack')][:50]
    raise CatalogError('Unknown provider')

def safe_relative(value):
    if not isinstance(value,str) or '\\' in value or '\0' in value or len(value)>512:
        raise CatalogError('Invalid archive path')
    parts=value.split('/')
    if any(p in ('','.','..') or ':' in p for p in parts): raise CatalogError('Invalid archive path')
    return Path(*parts)

CONTENT_DIRS={'mods','config','defaultconfigs','kubejs','scripts','datapacks','resourcepacks','global_packs','patchouli_books','openloader','crafttweaker','serverconfig'}

def content_path(value):
    p=safe_relative(value)
    if len(p.parts)<2 or p.parts[0] not in CONTENT_DIRS:
        raise CatalogError('Pack contains unsupported server content path')
    if p.parts[0]=='mods' and (len(p.parts)!=2 or p.suffix.lower()!='.jar'):
        raise CatalogError('Unsupported mod file path')
    return p

def bounded_setting(cfg, key, default, minimum, maximum):
    value=cfg.get(key,default)
    if type(value) is not int or not minimum<=value<=maximum:
        raise CatalogError(f'Invalid administrator setting: {key}')
    return value


class Payload:
    def __init__(self,root,cfg=None):
        cfg=cfg or {}
        self.root=root; self.total=0; self.files=0; self.deadline=time.monotonic()+1800
        self.archive_limit=bounded_setting(cfg,'max_pack_archive_mb',512,512,2048)*1024**2
        self.total_limit=bounded_setting(cfg,'max_pack_total_mb',3072,3072,8192)*1024**2
    def write(self,stream,dest,hashes=None,size=None,limit=LIMIT,replace=False):
        if size is not None and (type(size) is not int or not 0<=size<=limit): raise CatalogError('Provider file too large')
        self.files+=1
        if self.files>3000: raise CatalogError('Too many pack files')
        dest.parent.mkdir(parents=True,exist_ok=True)
        if dest.exists() and not replace: raise CatalogError('Conflicting pack file paths')
        hs={alg:hashlib.new(alg) for alg in (hashes or {})}
        count=0
        with dest.open('wb' if replace else 'xb') as f:
            while chunk:=stream.read(1024**2):
                count+=len(chunk); self.total+=len(chunk)
                if time.monotonic()>self.deadline or count>limit or self.total>self.total_limit or (size is not None and count>size): raise CatalogError('Pack download limit exceeded')
                for h in hs.values():h.update(chunk)
                f.write(chunk)
        if (size is not None and count!=size) or any(h.hexdigest().lower()!=hashes[alg].lower() for alg,h in hs.items()):
            raise CatalogError('Provider checksum or size mismatch')
    def download(self,url,dest,hashes=None,size=None,key=None,hosts=None):
        # Only the two internally named temporary pack archives get the optional larger limit.
        is_archive=dest.name in ('pack.zip','server-pack.zip') and not dest.is_relative_to(self.root)
        limit=self.archive_limit if is_archive else LIMIT
        with open_url(url,hosts or DOWNLOAD_HOSTS,key) as r:self.write(r,dest,hashes,size,limit=limit)
    def overrides(self,z,prefix):
        prefix=prefix.rstrip('/')+'/'
        for info in z.infolist():
            if not info.filename.startswith(prefix) or info.is_dir():continue
            name=info.filename[len(prefix):]
            # Never execute supplied launcher scripts, and keep server port/EULA managed by us.
            if name=='server.properties':
                if stat.S_ISLNK(info.external_attr>>16):raise CatalogError('Symlink in pack')
                with z.open(info) as r:self.write(r,self.root/name,size=info.file_size,limit=256*1024,replace=True)
                continue
            if '/' not in name:
                if name in ('server.properties','eula.txt','start.sh','run.sh','start.bat','run.bat','user_jvm_args.txt','README.txt','README.md','options.txt','icon.png'):continue
                raise CatalogError('Unsupported top-level pack override')
            p=content_path(name)
            if stat.S_ISLNK(info.external_attr>>16):raise CatalogError('Symlink in pack')
            with z.open(info) as r:self.write(r,self.root/p,size=info.file_size,replace=True)

def mr_file(v,suffix):
    files=[f for f in v['files'] if f['filename'].lower().endswith(suffix)]
    if not files:raise CatalogError('No matching provider file')
    return next((f for f in files if f.get('primary')),files[0])

def mr_download(payload,f,dest):
    sha=f['hashes'].get('sha512')
    if not isinstance(sha,str) or not re.fullmatch('[a-fA-F0-9]{128}',sha):raise CatalogError('Missing Modrinth SHA-512')
    payload.download(f['url'],dest,{'sha512':sha},f.get('size'),hosts={'cdn.modrinth.com'})

def cf_file(project,version):
    f=cf(f'/mods/{cf_id(project)}/files/{cf_id(version)}')
    if str(f['modId'])!=str(project) or not f.get('isAvailable') or not f.get('downloadUrl'):
        raise CatalogError('CurseForge file unavailable or third-party download prohibited')
    return f

def cf_download(payload,f,dest):
    sha=next((x['value'] for x in f.get('hashes',[]) if x['algo']==1),None)
    if not sha or not re.fullmatch('[a-fA-F0-9]{40}',sha):raise CatalogError('Missing CurseForge SHA-1')
    payload.download(f['downloadUrl'],dest,{'sha1':sha},f.get('fileLength'),key=cf_key(),hosts=CF_CDN)

def compatible_mr(project,version,game,loader,kind):
    p=get(f'{MR}/project/{token(project)}'); v=get(f'{MR}/version/{token(version)}')
    if v['project_id']!=p['id'] or p['project_type']!=kind or game not in v['game_versions'] or loader not in v['loaders']:
        raise CatalogError('Modrinth version is incompatible')
    if p.get('server_side')=='unsupported' or v.get('environment') in ('client_only','singleplayer_only'):
        raise CatalogError('Client-only Modrinth project')
    return p,v

def compatible_cf(project,version,game,loader,kind):
    p=cf('/mods/'+cf_id(project)); f=cf_file(project,version)
    if p.get('classId')!=(6 if kind=='mod' else 4471) or game not in f['gameVersions'] or loader.lower() not in [x.lower() for x in f['gameVersions']]:
        raise CatalogError('CurseForge version is incompatible')
    return p,f

def install_mods(payload,refs,game,loader):
    chosen={}; incompatible=[]; explicit={(r.provider,r.project_id):r.version_id for r in refs}
    def add(provider,project,version):
        key=(provider,str(project)); version=str(version)
        if key in chosen:
            if chosen[key]!=version:raise CatalogError('Conflicting dependency versions')
            return
        if len(chosen)>=300:raise CatalogError('Too many required mods')
        chosen[key]=version
        if provider=='modrinth':
            p,v=compatible_mr(project,version,game,loader,'mod'); f=mr_file(v,'.jar')
            mr_download(payload,f,payload.root/content_path('mods/'+f['filename']))
            for dep in v.get('dependencies',[]):
                if dep['dependency_type']=='incompatible':incompatible.append(dep);continue
                if dep['dependency_type']!='required':continue
                pid=dep.get('project_id'); vid=dep.get('version_id')
                if vid and not pid:pid=get(f'{MR}/version/{token(vid)}')['project_id']
                if not pid:raise CatalogError('Unresolved Modrinth dependency')
                if not vid:
                    if (provider,pid) in chosen:vid=chosen[(provider,pid)]
                    elif (provider,pid) in explicit:vid=explicit[(provider,pid)]
                    else:vid=next((x['id'] for x in mr_versions(pid,game,loader) if x.get('version_type')=='release'),None)
                if not vid:raise CatalogError('No compatible dependency release')
                add(provider,pid,vid)
        else:
            p,f=compatible_cf(project,version,game,loader,'mod')
            cf_download(payload,f,payload.root/content_path('mods/'+f['fileName']))
            for dep in f.get('dependencies',[]):
                if dep['relationType']==5:incompatible.append({'cf_project':str(dep['modId'])});continue
                if dep['relationType']!=3:continue
                pid=str(dep['modId']); vid=chosen.get((provider,pid)) or explicit.get((provider,pid))
                if not vid:vid=next((str(x['id']) for x in cf_versions(pid,game,loader) if x.get('isAvailable')),None)
                if not vid:raise CatalogError('No compatible CurseForge dependency')
                add(provider,pid,vid)
    for r in refs:add(r.provider,r.project_id,r.version_id)
    for dep in incompatible:
        if ('curseforge',dep.get('cf_project')) in chosen or ('modrinth',dep.get('project_id')) in chosen or dep.get('version_id') in chosen.values():
            raise CatalogError('Incompatible mods selected')

def zip_json(z,name):
    if len(z.infolist())>10000:raise CatalogError('Too many archive entries')
    info=z.getinfo(name)
    if info.file_size>8*1024**2:raise CatalogError('Pack manifest too large')
    return json.loads(z.read(info))

def install_pack(payload,ref,game,loader,temp):
    archive=temp/'pack.zip'
    if ref.provider=='modrinth':
        _,v=compatible_mr(ref.project_id,ref.version_id,game,loader,'modpack')
        mr_download(payload,mr_file(v,'.mrpack'),archive)
        with zipfile.ZipFile(archive) as z:
            idx=zip_json(z,'modrinth.index.json'); deps=idx['dependencies']; lk={'fabric':'fabric-loader','forge':'forge','neoforge':'neoforge'}[loader]
            if idx.get('formatVersion')!=1 or idx.get('game')!='minecraft' or deps.get('minecraft')!=game or set(deps)!={'minecraft',lk}:raise CatalogError('Unsupported pack loader or version')
            lv=token(deps[lk])
            for f in idx['files']:
                if f.get('env',{}).get('server') in ('unsupported','optional'):continue
                sha=f['hashes']['sha512']
                if not re.fullmatch('[a-fA-F0-9]{128}',sha):raise CatalogError('Invalid pack hash')
                p=content_path(f['path']); urls=f['downloads']
                # Restrict to Modrinth CDN; other allowed-by-format hosts are not supported here.
                url=next((u for u in urls if urlsplit(u).hostname=='cdn.modrinth.com'),None)
                if not url:raise CatalogError('Pack uses unsupported download host')
                payload.download(url,payload.root/p,{'sha512':sha},f['fileSize'],hosts={'cdn.modrinth.com'})
            payload.overrides(z,'overrides');payload.overrides(z,'server-overrides')
        return lv
    _,f=compatible_cf(ref.project_id,ref.version_id,game,loader,'modpack')
    cf_download(payload,f,archive)
    with zipfile.ZipFile(archive) as z:
        idx=zip_json(z,'manifest.json'); m=idx['minecraft']; loaders=[x['id'] for x in m['modLoaders'] if x.get('primary')]
        if idx.get('manifestVersion')!=1 or m['version']!=game or len(loaders)!=1 or not loaders[0].startswith(loader+'-'):raise CatalogError('Unsupported CurseForge pack loader or version')
        lv=token(loaders[0][len(loader)+1:])
        # A published server pack avoids installing client-only mods from the client manifest.
        server_id=f.get('serverPackFileId')
        if not server_id:raise CatalogError('CurseForge pack has no published server pack')
    server=cf_file(ref.project_id,str(server_id)); sp=temp/'server-pack.zip';cf_download(payload,server,sp)
    with zipfile.ZipFile(sp) as z:
        if len(z.infolist())>10000:raise CatalogError('Too many archive entries')
        files=[i for i in z.infolist() if not i.is_dir()]
        # Common archives have a single enclosing folder.
        direct=any(i.filename.startswith('mods/') for i in files)
        prefixes={i.filename.split('/')[0] for i in files if '/' in i.filename}
        prefix='' if direct else (next(iter(prefixes))+'/' if len(prefixes)==1 else '')
        count=0
        for i in files:
            if not i.filename.startswith(prefix):continue
            name=i.filename[len(prefix):]
            if name=='server.properties':
                if stat.S_ISLNK(i.external_attr>>16):raise CatalogError('Symlink in server pack')
                with z.open(i) as r:payload.write(r,payload.root/name,size=i.file_size,limit=256*1024)
                continue
            if '/' not in name or name.split('/')[0] not in CONTENT_DIRS:continue
            p=content_path(name)
            if stat.S_ISLNK(i.external_attr>>16):raise CatalogError('Symlink in server pack')
            with z.open(i) as r:payload.write(r,payload.root/p,size=i.file_size)
            if p.parts[0]=='mods':count+=1
        if not count:raise CatalogError('Server pack does not contain directly installable mods')
    return lv

def prepare(spec,root,cfg=None):
    """Only downloads and parses data. Never runs installer or mod code as Engine."""
    import tempfile
    payload=Payload(root,cfg)
    game,loader,lv=spec.version,spec.loader,spec.loader_version
    artifact,major=mc.server_metadata(game)
    mc.download_jar(root/'server.jar',artifact)
    with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
        if spec.pack:lv=install_pack(payload,spec.pack,game,loader,Path(tmp))
        elif spec.mods:install_mods(payload,spec.mods,game,loader)
        elif getattr(spec,'custom_upload',False):
            import mc_upload
            uploads=root.parent/'uploads'
            files=sorted(uploads.iterdir())
            if not files:raise CatalogError('Завантажені моди відсутні. Створіть сервер повторно.')
            for file in files:
                if not file.is_file() or file.is_symlink():raise CatalogError('Invalid uploaded mod')
                with file.open('rb') as f:payload.write(f,root/'mods'/mc_upload.filename(file.name),size=file.stat().st_size,limit=mc_upload.MAX_FILE)
    args=[];legacy=None
    if loader=='fabric':
        if lv not in loader_versions(game,loader):raise CatalogError('Fabric loader is not supported for this game version')
        installer=next((v['version'] for v in get(FAB+'/versions/installer') if v.get('stable')),None)
        if not installer:raise CatalogError('No stable Fabric installer')
        payload.download(f'{FAB}/versions/loader/{token(game)}/{token(lv)}/{token(installer)}/server/jar',root/'fabric.jar',hosts={'meta.fabricmc.net'})
        args=['-jar','fabric.jar']
    elif loader=='forge':
        coord=forge_installer(payload,game,lv)
        if legacy_forge(game):
            # Keep the actual coordinate: older installers may output either
            # forge-<coordinate>.jar or forge-<coordinate>-universal.jar.
            args=['-jar','adaptive-forge-server.jar']
            legacy={'coordinate':coord,'log4j_arg':legacy_log4j(payload,game)}
        else:args=['@libraries/net/minecraftforge/forge/'+coord+'/unix_args.txt']
    elif loader=='neoforge':
        if not spec.pack and not getattr(spec,'custom_upload',False):raise CatalogError('NeoForge requires a modpack or uploaded mods')
        if getattr(spec,'custom_upload',False) and lv not in loader_versions(game,loader):raise CatalogError('NeoForge loader does not support selected Minecraft version')
        coord=token(lv); url=f'{NEOFORGE}/{coord}/neoforge-{coord}-installer.jar'
        sha=raw(url+'.sha1').decode().strip().split()[0]
        if not re.fullmatch('[a-fA-F0-9]{40}',sha):raise CatalogError('Missing NeoForge installer checksum')
        payload.download(url,root/'neoforge-installer.jar',{'sha1':sha},hosts={'maven.neoforged.net'})
        with zipfile.ZipFile(root/'neoforge-installer.jar') as installer:
            if zip_json(installer,'install_profile.json').get('minecraft')!=game:
                raise CatalogError('NeoForge installer does not match the selected Minecraft version')
        args=['@libraries/net/neoforged/neoforge/'+coord+'/unix_args.txt']
    else:args=['-jar','server.jar']
    hashes={str(p.relative_to(root)):mc.hash_file(p) for p in root.rglob('*') if p.is_file()}
    plan={'java_major':major,'loader_version':lv,'args':args,'payload_sha256':hashes}
    if legacy is not None:plan['legacy_forge']=legacy
    return plan
