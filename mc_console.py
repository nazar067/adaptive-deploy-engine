"""Private FIFO to Minecraft stdin; no shell, no RCON, no network listener."""
import os
import re
import stat
from pathlib import Path


def directory(slot):
    if not re.fullmatch(r'minecraft-(?:0[1-9]|10)',slot):
        raise ValueError('Invalid Minecraft slot')
    return Path('/run/adaptive-mc-'+slot)


def attach_stdin(slot):
    # Linux FIFO opened RDWR keeps stdin alive when no admin is typing.
    path = directory(slot)/'console.fifo'
    path.unlink(missing_ok=True)
    os.mkfifo(path,0o660)
    path.chmod(0o660)
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    try:
        os.dup2(fd,0,inheritable=True)
    finally:
        if fd != 0:
            os.close(fd)


def send(slot,command):
    if not isinstance(command,str) or not command.strip() or any(ord(c)<32 or ord(c)==127 for c in command):
        raise ValueError('Enter one Minecraft command')
    command = command.strip().removeprefix('/')
    raw = (command+'\n').encode('utf-8')
    if not command or len(raw)>1024:
        raise ValueError('Command exceeds 1023 bytes')
    # Stop via the web panel rather than stdin; systemd owns lifecycle.
    if command.split()[0].lower() in ('stop','minecraft:stop','restart','minecraft:restart'):
        raise ValueError('Use the server Stop button')
    d = os.open(directory(slot),os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    try:
        info=os.stat('console.fifo',dir_fd=d,follow_symlinks=False)
        if not stat.S_ISFIFO(info.st_mode):
            raise ValueError('Invalid console FIFO')
        fd=os.open('console.fifo',os.O_WRONLY|os.O_NONBLOCK|os.O_NOFOLLOW,dir_fd=d)
        try:
            if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                raise ValueError('Invalid console FIFO')
            if os.write(fd,raw)!=len(raw):
                raise OSError('Incomplete command')
        finally:
            os.close(fd)
    finally:
        os.close(d)
