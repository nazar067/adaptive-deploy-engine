"""Validate administrator-uploaded mod JARs before they enter a workload.
No uploaded code is executed here. A clean antivirus result is not a trust guarantee.
"""
import json
import os
import re
import stat
import subprocess
import tomllib
import zipfile
from pathlib import Path

MIB=1024**2
MAX_FILE=128*MIB
MAX_TOTAL=512*MIB
MAX_REQUEST=513*MIB
MAX_FILES=500
MAX_ENTRIES=30000
MAX_EXPANDED=256*MIB
MAX_EXPANDED_TOTAL=2048*MIB
MAX_METADATA=MIB
NAME=re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.+()\[\] ,@!\-]{0,199}\.jar\Z',re.I|re.ASCII)
VERSION=re.compile(r'\d+(?:\.\d+){1,3}\Z')

class UploadError(ValueError):
    pass

def filename(value):
    if not isinstance(value,str) or not NAME.fullmatch(value) or '..' in value:
        raise UploadError('Неприпустима назва файла. Потрібен звичайний .jar файл без шляху.')
    return value


def exact_fabric_mismatch(rule,version):
    # Fabric accepts ranges, wildcards, alternatives and predicates. Reject only
    # unambiguous exact matches; the real loader validates all other predicates.
    rules=rule if isinstance(rule,list) else [rule]
    exact=[r.lstrip('=') for r in rules if isinstance(r,str) and VERSION.fullmatch(r.lstrip('='))]
    return bool(rules) and VERSION.fullmatch(version) and len(exact)==len(rules) and all(numeric(r)!=numeric(version) for r in exact)


def numeric(x):return tuple((list(map(int,x.split('.')))+[0]*4)[:4])


def maven_mismatch(rule,version):
    # Numeric simple intervals only. Maven qualifiers/unions are left to loader.
    if not isinstance(rule,str) or not VERSION.fullmatch(version):return False
    exact=re.fullmatch(r'\[(\d+(?:\.\d+){1,3})\]',rule)
    if exact:return numeric(version)!=numeric(exact[1])
    m=re.fullmatch(r'([\[(])\s*(\d+(?:\.\d+){1,3})?\s*,\s*(\d+(?:\.\d+){1,3})?\s*([\])])',rule)
    if not m:return False
    v=numeric(version);lo=numeric(m[2]) if m[2] else None;hi=numeric(m[3]) if m[3] else None
    return (lo is not None and (v<lo or (v==lo and m[1]=='('))) or (hi is not None and (v>hi or (v==hi and m[4]==')')))


def legacy_forge_metadata(z,seen,game,reject):
    """Inspect FML-era metadata without importing or executing a mod class."""
    if 'mcmod.info' in seen:
        if z.getinfo('mcmod.info').file_size>MAX_METADATA:reject('метадані мода завеликі.')
        data=json.loads(z.read('mcmod.info').decode('utf-8-sig'))
        mods=data.get('modList',[data] if 'modid' in data else []) if isinstance(data,dict) else data
        if not isinstance(mods,list) or not all(isinstance(m,dict) for m in mods):reject('некоректний mcmod.info.')
        for mod in mods:
            if mod.get('clientSideOnly') is True:reject('мод призначений лише для клієнта Minecraft.')
            accepted=mod.get('acceptedMinecraftVersions')
            if accepted and (maven_mismatch(accepted,game) or (isinstance(accepted,str) and VERSION.fullmatch(accepted) and numeric(accepted)!=numeric(game))):reject(f'потрібна інша версія Minecraft: {str(accepted)[:100]}, вибрано {game}.')
            declared=mod.get('mcversion')
            if not accepted and isinstance(declared,str) and VERSION.fullmatch(declared):
                if numeric(declared)[:2]!=numeric(game)[:2] or (declared.count('.')>=2 and numeric(declared)!=numeric(game)):
                    reject(f'у mcmod.info зазначено Minecraft {declared}, вибрано {game}.')
        if mods:return
    # Some old coremods and @Mod classes have no mcmod.info. Recognize their
    # FML markers, leaving real dependency/range validation to Forge itself.
    if 'META-INF/MANIFEST.MF' in seen:
        info=z.getinfo('META-INF/MANIFEST.MF')
        if info.file_size<=MAX_METADATA and re.search(rb'(?mi)^FMLCorePlugin:[ \t]*[^\r\n]+',z.read(info)):return
    for info in z.infolist():
        if info.filename.endswith('.class'):
            with z.open(info) as f:
                data=f.read(min(info.file_size,MAX_METADATA))
            if data.startswith(b'\xca\xfe\xba\xbe') and any(marker in data for marker in (b'Lcpw/mods/fml/common/Mod;',b'Lnet/minecraftforge/fml/common/Mod;')):return
    reject('не знайдено метаданих старого Forge (mcmod.info, @Mod або FMLCorePlugin).')


def inspect_jar(path,loader,game,loader_version,remaining=MAX_EXPANDED_TOTAL):
    name=filename(path.name)
    def reject(message):raise UploadError(f'{name}: {message}')
    try:
        with path.open('rb') as f:
            if f.read(4)!=b'PK\x03\x04':reject('файл не є звичайним JAR/ZIP архівом.')
        with zipfile.ZipFile(path) as z:
            entries=z.infolist()
            expanded=sum(i.file_size for i in entries)
            if not entries or len(entries)>MAX_ENTRIES or expanded>min(MAX_EXPANDED,remaining):
                reject('перевищено безпечні ліміти вмісту JAR.')
            seen=set()
            for i in entries:
                p=i.filename.rstrip('/')
                if (not p or '\x00' in i.orig_filename or '\\' in p or ':' in p or any(x in ('','.','..') for x in p.split('/'))
                    or any(ord(c)<32 for c in p) or p in seen or i.flag_bits&1
                    or i.compress_type not in (zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED)
                    or stat.S_ISLNK(i.external_attr>>16)):
                    reject('архів містить небезпечні, зашифровані або дубльовані записи.')
                seen.add(p)
            markers={'fabric':'fabric.mod.json','forge':'META-INF/mods.toml','neoforge':'META-INF/neoforge.mods.toml'}
            marker=markers[loader]
            old_fml=loader=='forge' and re.fullmatch(r'1\.(?:7|8|9|10|11|12)(?:\.\d+)?',game) is not None
            if old_fml:
                if any(m in seen for m in markers.values()):reject('несумісні сучасні метадані мода для старого Forge.')
                legacy_forge_metadata(z,seen,game,reject)
                if z.testzip() is not None:reject('пошкоджений JAR (CRC).')
                return expanded
            # Early NeoForge releases used mods.toml as well.
            if loader=='neoforge' and marker not in seen and markers['forge'] in seen:
                marker=markers['forge']
            if marker not in seen:
                found=[k for k,v in markers.items() if v in seen]
                reject('несумісний завантажувач: вибрано '+loader+', у файлі '+('/'.join(found) if found else 'немає метаданих підтримуваного мода')+'.')
            if z.getinfo(marker).file_size>MAX_METADATA:reject('метадані мода завеликі.')
            if loader=='fabric':
                data=json.loads(z.read(marker));deps=data.get('depends',{})
                if data.get('environment')=='client':reject('мод призначений лише для клієнта Minecraft.')
                for key,version in [('minecraft',game),('fabricloader',loader_version)]:
                    if exact_fabric_mismatch(deps.get(key),version):reject(f'потрібна інша версія {key}: {str(deps[key])[:100]}, вибрано {version}.')
            else:
                data=tomllib.loads(z.read(marker).decode('utf-8'))
                if loader=='forge' and markers['neoforge'] in seen and markers['forge'] not in seen:reject('потрібен NeoForge.')
                deps=[d for group in data.get('dependencies',{}).values() for d in group if isinstance(d,dict)]
                ids={d.get('modId') for d in deps}
                if loader=='forge' and 'neoforge' in ids and 'forge' not in ids:reject('потрібен NeoForge, а вибрано Forge.')
                if loader=='neoforge' and 'forge' in ids and 'neoforge' not in ids:reject('потрібен Forge, а вибрано NeoForge.')
                for d in deps:
                    if d.get('mandatory') is False or d.get('type') in ('optional','incompatible','discouraged') or d.get('side')=='CLIENT':continue
                    key=d.get('modId'); version=game if key=='minecraft' else loader_version if key==loader else None
                    if version and maven_mismatch(d.get('versionRange'),version):reject(f'потрібна інша версія {key}: {str(d["versionRange"])[:100]}, вибрано {version}.')
            if z.testzip() is not None:reject('пошкоджений JAR (CRC).')
            return expanded
    except UploadError:raise
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError,zipfile.BadZipFile,NotImplementedError,OverflowError) as e:
        raise UploadError(f'{name}: пошкоджений JAR або некоректні метадані.') from None


def scan_directory(directory):
    # Run as Engine UID, never as root, and do not inherit API credentials.
    try:
        result=subprocess.run(['/usr/bin/clamscan','--recursive','--infected','--no-summary',
            '--alert-encrypted=yes','--alert-exceeds-max=yes','--max-filesize=256M',
            '--max-scansize=512M','--max-files=40000','--max-scantime=300000','--fail-if-cvd-older-than=7',str(directory)],
            env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8','HOME':'/tmp'},
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=480,check=False)
    except (OSError,subprocess.TimeoutExpired):
        raise UploadError('Антивірусна перевірка недоступна або перевищила час очікування. Зверніться до адміністратора.') from None
    if result.returncode==1:
        names=[]
        for line in result.stdout.decode('utf-8','replace').splitlines():
            if line.endswith(' FOUND'):
                candidate=Path(line.split(': ',1)[0]).name
                if NAME.fullmatch(candidate):names.append(candidate)
        suffix=': '+', '.join(names)[:180] if names else ''
        raise UploadError('ClamAV виявив загрозу або перевищення лімітів сканування'+suffix+'. Файли відхилено.')
    if result.returncode!=0 or result.stderr.strip():
        raise UploadError('ClamAV не зміг завершити перевірку. Перевірте встановлення та актуальність баз антивіруса.')


def receive_files(files,directory,spec):
    if not 1<=len(files)<=MAX_FILES:raise UploadError(f'Оберіть від 1 до {MAX_FILES} JAR-файлів.')
    total=0;expanded=0;names=set()
    for upload in files:
        name=filename(upload.filename)
        if name.casefold() in names:raise UploadError(f'Повторювана назва мода: {name}')
        names.add(name.casefold());size=0;dest=directory/name
        with dest.open('xb') as f:
            while chunk:=upload.file.read(MIB):
                size+=len(chunk);total+=len(chunk)
                if size>MAX_FILE or total>MAX_TOTAL:raise UploadError('Ліміт: 128 МіБ на JAR, 512 МіБ на всі файли.')
                f.write(chunk)
        if not size:raise UploadError(f'{name}: файл порожній.')
        expanded+=inspect_jar(dest,spec.loader,spec.version,spec.loader_version,MAX_EXPANDED_TOTAL-expanded)
    scan_directory(directory)
