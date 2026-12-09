"""Bounded, read-only export of a single workload's regular mod JARs."""
import os
import stat
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass

MAX_MODS = 3000
MAX_ENTRIES = 10000
MAX_BYTES = 8 * 1024**3
CHUNK = 1024**2
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


@contextmanager
def mods_directory(root):
    root_fd = os.open(root, DIR_FLAGS)
    try:
        data_fd = os.open('data', DIR_FLAGS, dir_fd=root_fd)
        try:
            fd = os.open('mods', DIR_FLAGS, dir_fd=data_fd)
            try:
                if os.fstat(fd).st_uid != os.fstat(root_fd).st_uid:
                    raise ValueError('Invalid mods directory owner')
                yield fd
            finally:
                os.close(fd)
        finally:
            os.close(data_fd)
    finally:
        os.close(root_fd)


def safe_name(name):
    # ZIP consumers may run on Windows; avoid ambiguous archive paths and control characters.
    return (name.lower().endswith('.jar') and not any(c in name for c in '\\/:')
            and all(32 <= ord(c) != 127 and not 0xD800 <= ord(c) <= 0xDFFF for c in name))


@dataclass(frozen=True)
class Mod:
    name: str
    info: os.stat_result


def scan(fd):
    owner = os.fstat(fd).st_uid
    result = []
    with os.scandir(fd) as entries:
        for i, entry in enumerate(entries):
            if i >= MAX_ENTRIES:
                raise ValueError('Too many entries in mods directory')
            if not safe_name(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1:
                continue
            result.append(Mod(entry.name, info))
            if len(result) > MAX_MODS:
                raise ValueError('Too many mods to export')
    return sorted(result, key=lambda x: (x.name.casefold(), x.name))


def same_file(a, b):
    return (stat.S_ISREG(b.st_mode) and b.st_nlink == 1 and
            (a.st_dev, a.st_ino, a.st_uid, a.st_size, a.st_mtime_ns) ==
            (b.st_dev, b.st_ino, b.st_uid, b.st_size, b.st_mtime_ns))


class ZipSink:
    """An unseekable ZIP output; drain after each write to bound memory."""
    def __init__(self):
        self.buffer = bytearray()
        self.position = 0

    def write(self, data):
        self.buffer.extend(data)
        self.position += len(data)
        return len(data)

    def tell(self):
        return self.position

    def flush(self):
        pass

    def drain(self):
        data = bytes(self.buffer)
        self.buffer.clear()
        return data


def stream_zip(fd, mods):
    if sum(m.info.st_size for m in mods) > MAX_BYTES:
        raise ValueError('Mods archive exceeds 8 GiB')
    sink = ZipSink()
    # JARs are already ZIP-compressed. Do not spend CPU recompressing them.
    with zipfile.ZipFile(sink, 'w', compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        for mod in mods:
            file_fd = os.open(mod.name, FILE_FLAGS, dir_fd=fd)
            with os.fdopen(file_fd, 'rb') as source:
                if not same_file(mod.info, os.fstat(source.fileno())):
                    raise OSError('Mod changed during export')
                with archive.open('mods/' + mod.name, 'w', force_zip64=True) as target:
                    yield sink.drain()
                    remaining = mod.info.st_size
                    while remaining:
                        chunk = source.read(min(CHUNK, remaining))
                        if not chunk:
                            raise OSError('Mod changed during export')
                        remaining -= len(chunk)
                        target.write(chunk)
                        yield sink.drain()
                    if source.read(1) or not same_file(mod.info, os.fstat(source.fileno())):
                        raise OSError('Mod changed during export')
                yield sink.drain()
    yield sink.drain()
