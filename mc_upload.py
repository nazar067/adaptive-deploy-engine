"""Validate administrator-uploaded mod JARs before they enter a workload.
No uploaded code is executed here. A clean antivirus result is not a trust guarantee.
"""
import json
import os
import re
import stat
import tomllib
import zipfile
from pathlib import Path
import mc_antivirus

MIB=1024**2
MAX_FILE=128*MIB
MAX_TOTAL=512*MIB
MAX_REQUEST=513*MIB
MAX_FILES=500
MAX_ENTRIES=30000
MAX_EXPANDED=256*MIB
MAX_EXPANDED_TOTAL=2048*MIB
MAX_METADATA=MIB
MAX_COMPATIBILITY_WARNINGS=100
NAME=re.compile(r'[A-Za-z0-9_+][A-Za-z0-9_.+()\[\] ,@!\-]{0,199}\.jar\Z',re.I|re.ASCII)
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


def legacy_forge_metadata(z,seen,game,reject,warn):
    """Inspect FML-era metadata without importing or executing a mod class."""
    if 'mcmod.info' in seen:
        if z.getinfo('mcmod.info').file_size>MAX_METADATA:reject('метадані мода завеликі.')
        data=json.loads(z.read('mcmod.info').decode('utf-8-sig'))
        mods=data.get('modList',[data] if 'modid' in data else []) if isinstance(data,dict) else data
        if not isinstance(mods,list) or not all(isinstance(m,dict) for m in mods):reject('некоректний mcmod.info.')
        for mod in mods:
            if mod.get('clientSideOnly') is True:warn('мод призначений лише для клієнта Minecraft.')
            accepted=mod.get('acceptedMinecraftVersions')
            if accepted and (maven_mismatch(accepted,game) or (isinstance(accepted,str) and VERSION.fullmatch(accepted) and numeric(accepted)!=numeric(game))):warn(f'потрібна інша версія Minecraft: {str(accepted)[:100]}, вибрано {game}.')
            declared=mod.get('mcversion')
            if not accepted and isinstance(declared,str) and VERSION.fullmatch(declared):
                if numeric(declared)[:2]!=numeric(game)[:2] or (declared.count('.')>=2 and numeric(declared)!=numeric(game)):
                    warn(f'у mcmod.info зазначено Minecraft {declared}, вибрано {game}.')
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
    warn('не знайдено метаданих старого Forge (mcmod.info, @Mod або FMLCorePlugin).')


def inspect_jar(path,loader,game,loader_version,remaining=MAX_EXPANDED_TOTAL,*,warnings=None):
    """Strict archive validation; advisory compatibility checks only.

    The selected loader is responsible for final mod compatibility. Never
    suppress archive/metadata parsing errors or antivirus failures as warnings.
    """
    name=filename(path.name)
    def reject(message):raise UploadError(f'{name}: {message}')
    def warn(message):
        if warnings is None:return
        if len(warnings)<MAX_COMPATIBILITY_WARNINGS:
            detail=''.join(c if c.isprintable() else '?' for c in message)[:300]
            warnings.append(f'{name}: {detail}')
        elif len(warnings)==MAX_COMPATIBILITY_WARNINGS:
            warnings.append('Інші попередження приховано (ліміт відображення). Перевірте журнал запуску.')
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
            # Always check CRC, including JARs without recognized loader metadata.
            if z.testzip() is not None:reject('пошкоджений JAR (CRC).')
            markers={'fabric':'fabric.mod.json','forge':'META-INF/mods.toml','neoforge':'META-INF/neoforge.mods.toml'}
            marker=markers[loader]
            old_fml=loader=='forge' and re.fullmatch(r'1\.(?:7|8|9|10|11|12)(?:\.\d+)?',game) is not None
            if old_fml:
                if any(m in seen for m in markers.values()):warn('несумісні сучасні метадані мода для старого Forge.')
                legacy_forge_metadata(z,seen,game,reject,warn)
                return expanded
            # Early NeoForge releases used mods.toml as well.
            if loader=='neoforge' and marker not in seen and markers['forge'] in seen:
                marker=markers['forge']
            if marker not in seen:
                found=[k for k,v in markers.items() if v in seen]
                warn('несумісний завантажувач: вибрано '+loader+', у файлі '+('/'.join(found) if found else 'немає метаданих підтримуваного мода')+'.')
                return expanded
            if z.getinfo(marker).file_size>MAX_METADATA:reject('метадані мода завеликі.')
            if loader=='fabric':
                data=json.loads(z.read(marker));deps=data.get('depends',{})
                if data.get('environment')=='client':warn('мод призначений лише для клієнта Minecraft.')
                for key,version in [('minecraft',game),('fabricloader',loader_version)]:
                    if exact_fabric_mismatch(deps.get(key),version):warn(f'потрібна інша версія {key}: {str(deps[key])[:100]}, вибрано {version}.')
            else:
                data=tomllib.loads(z.read(marker).decode('utf-8'))
                if loader=='forge' and markers['neoforge'] in seen and markers['forge'] not in seen:warn('потрібен NeoForge.')
                deps=[d for group in data.get('dependencies',{}).values() for d in group if isinstance(d,dict)]
                deps=[d for d in deps if d.get('mandatory') is not False and d.get('type') not in ('optional','incompatible','discouraged') and d.get('side')!='CLIENT']
                ids={d.get('modId') for d in deps}
                if loader=='forge' and 'neoforge' in ids and 'forge' not in ids:warn('потрібен NeoForge, а вибрано Forge.')
                if loader=='neoforge' and 'forge' in ids and 'neoforge' not in ids:warn('потрібен Forge, а вибрано NeoForge.')
                for d in deps:
                    key=d.get('modId'); version=game if key=='minecraft' else loader_version if key==loader else None
                    if version and maven_mismatch(d.get('versionRange'),version):warn(f'потрібна інша версія {key}: {str(d["versionRange"])[:100]}, вибрано {version}.')
            return expanded
    except UploadError:raise
    except (OSError,ValueError,TypeError,KeyError,AttributeError,RuntimeError,zipfile.BadZipFile,NotImplementedError,OverflowError) as e:
        raise UploadError(f'{name}: пошкоджений JAR або некоректні метадані.') from None


def validate_directory(directory,spec,*,warnings=None):
    files=sorted(directory.iterdir())
    if not 1<=len(files)<=MAX_FILES:raise UploadError('Завантажені моди відсутні або перевищено ліміт.')
    total=0;expanded=0;names=set()
    for path in files:
        name=filename(path.name)
        info=path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink!=1:raise UploadError('Некоректний завантажений JAR.')
        if name.casefold() in names:raise UploadError('Повторювана назва мода.')
        names.add(name.casefold());total+=info.st_size
        if not 0<info.st_size<=MAX_FILE or total>MAX_TOTAL:raise UploadError('Перевищено ліміти завантаження модів.')
        expanded+=inspect_jar(path,spec.loader,spec.version,spec.loader_version,MAX_EXPANDED_TOTAL-expanded,warnings=warnings)
    return files


def scan_directory(directory,progress=None):
    try:return mc_antivirus.scan_files(sorted(directory.iterdir()),progress)
    except mc_antivirus.AntivirusError as e:raise UploadError(str(e)) from None
    except OSError:raise UploadError('Не вдалося прочитати файл для антивірусної перевірки.') from None


def receive_files(files,directory,spec):
    if not 1<=len(files)<=MAX_FILES:raise UploadError(f'Оберіть від 1 до {MAX_FILES} JAR-файлів.')
    total=0;names=set()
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
