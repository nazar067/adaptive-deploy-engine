"""Shared, administrator-controlled Java runtimes. No package commands from clients."""
import platform
import subprocess
from pathlib import Path
import minecraft as mc

MAJORS = (8, 11, 16, 17, 21, 25)
ARCH = {'x86_64': 'amd64', 'aarch64': 'arm64'}.get(platform.machine(), platform.machine())

def find_java(cfg, major):
    paths = [cfg.get('java_paths', {}).get(str(major)),
             f'/usr/lib/jvm/java-{major}-openjdk-{ARCH}/bin/java',
             f'/usr/lib/jvm/java-{major}-openjdk-{ARCH}/jre/bin/java']
    for path in dict.fromkeys(paths):
        if not path or not Path(path).is_absolute():
            continue
        try:
            mc.verify_java(path, major)
            return path
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    raise ValueError(f'Java {major} is not installed or configured correctly')

def ensure_java(cfg, major):
    try:
        return find_java(cfg, major), False
    except ValueError:
        if not cfg.get('auto_install_java', True) or major not in MAJORS:
            raise
    try:
        subprocess.run(['/usr/bin/sudo', '-n', '/usr/local/sbin/adaptive-install-java', str(major)],
                       check=True, timeout=1200, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        raise ValueError(f'Automatic installation of Java {major} failed; check apt and system journal') from None
    return find_java(cfg, major), True
