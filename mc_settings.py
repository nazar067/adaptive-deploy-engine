"""Minecraft Java properties and bounded, non-following reads of workload data."""
import json
import os
import re
import stat
import tempfile
from pathlib import Path

BOOL = 'true false'.split()
# Only gameplay/ordinary server behavior is writable. Network, authentication,
# management endpoints, secrets and filesystem paths remain outside web editing.
BOOLEAN = ('white-list enforce-whitelist hardcore pvp allow-flight allow-nether '
           'force-gamemode generate-structures spawn-monsters spawn-animals spawn-npcs '
           'enable-command-block sync-chunk-writes enable-status hide-online-players '
           'broadcast-console-to-ops log-ips prevent-proxy-connections '
           'accepts-transfers use-native-transport enforce-secure-profile '
           'require-resource-pack').split()
INTS = {'view-distance': (2, 32), 'simulation-distance': (2, 32), 'max-players': (1, 500),
        'spawn-protection': (0, 256), 'player-idle-timeout': (0, 1440),
        'max-tick-time': (-1, 600000), 'max-world-size': (1, 29999984),
        'network-compression-threshold': (-1, 65536), 'rate-limit': (0, 100000),
        'op-permission-level': (1, 4), 'function-permission-level': (1, 4),
        'entity-broadcast-range-percentage': (10, 1000), 'pause-when-empty-seconds': (-1, 86400),
        'max-chained-neighbor-updates': (-1, 1000000), 'max-build-height': (64, 320),
        'chat-spam-threshold-seconds': (0, 3600), 'command-spam-threshold-seconds': (0, 3600)}
CHOICES = {'difficulty': ['peaceful', 'easy', 'normal', 'hard'],
           'gamemode': ['survival', 'creative', 'adventure', 'spectator'],
           'region-file-compression': ['deflate', 'lz4', 'none']}
TEXT = {'motd': 1024, 'level-seed': 256, 'level-type': 256, 'generator-settings': 4096,
        'resource-pack-prompt': 1024}

def schema():
    return ({k: {'kind': 'boolean'} for k in BOOLEAN} |
            {k: {'kind': 'integer', 'min': lo, 'max': hi} for k, (lo, hi) in INTS.items()} |
            {k: {'kind': 'select', 'options': values} for k, values in CHOICES.items()} |
            {k: {'kind': 'text', 'maxLength': n} for k, n in TEXT.items()})


def validate(values):
    if not isinstance(values, dict) or not values or len(values) > 80:
        raise ValueError('Select at least one supported setting')
    for key, value in values.items():
        if not isinstance(value, str) or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError('Invalid setting value')
        if key in BOOLEAN and value in BOOL:
            continue
        if key in INTS and re.fullmatch(r'-?[0-9]{1,10}', value):
            lo, hi = INTS[key]
            if lo <= int(value) <= hi:
                continue
        if key in CHOICES and value in CHOICES[key]:
            continue
        if key in TEXT and len(value) <= TEXT[key]:
            continue
        raise ValueError(f'Unsupported key or invalid value: {key[:80]}')
    return values


def unescape(text):
    def replace(m):
        x = m.group(1)
        if x.startswith('u') and len(x) == 5:
            return chr(int(x[1:], 16))
        return {'t': '\t', 'n': '\n', 'r': '\r', 'f': '\f'}.get(x, x)
    # Java Properties treats unknown escaped characters as literal characters.
    result = re.sub(r'\\(u[0-9a-fA-F]{4}|.)', replace, text)
    return result.encode('utf-16', 'surrogatepass').decode('utf-16', 'replace')


def parse_properties(raw):
    # Java Properties escaping, including continuations and whitespace separators.
    try: text = raw.decode('utf-8')
    except UnicodeDecodeError: text = raw.decode('latin-1')
    logical = []
    partial = ''
    continued = False
    for physical in re.split(r'\r\n|\n|\r', text):
        if not continued and physical.lstrip(' \t\f').startswith(('#', '!')):
            continue
        line = partial + (physical.lstrip(' \t\f') if continued else physical)
        if (len(line) - len(line.rstrip('\\'))) % 2:
            partial, continued = line[:-1], True
        else:
            logical.append(line)
            partial, continued = '', False
    if continued:
        logical.append(partial)
    out = {}
    for line in logical:
        line = line.lstrip(' \t\f')
        if not line or line.startswith(('#', '!')):
            continue
        escaped = False
        end = len(line)
        for i, char in enumerate(line):
            if not escaped and char in ' \t\f=:':
                end = i
                break
            escaped = char == '\\' and not escaped
        tail = line[end:].lstrip(' \t\f')
        if tail.startswith(('=', ':')):
            tail = tail[1:]
        key = unescape(line[:end])
        out[key] = unescape(tail.lstrip(' \t\f'))
    return out


def escape(text, key=False):
    result = []
    for i, c in enumerate(text):
        if c in '\\=:#!' or (c == ' ' and (key or i == 0)):
            result.append('\\' + c)
        elif c in '\t\r\n\f':
            result.append({'\t':'\\t', '\r':'\\r', '\n':'\\n', '\f':'\\f'}[c])
        elif not 32 <= ord(c) <= 126:
            raw = c.encode('utf-16-be', 'surrogatepass')
            result.extend('\\u' + raw[j:j+2].hex() for j in range(0, len(raw), 2))
        else:
            result.append(c)
    return ''.join(result)


def read_data_file(root, name, maximum=256*1024):
    # Never follow workload-owned paths as Engine, nor block on FIFO/device input.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        data = os.open('data', flags, dir_fd=fd)
        try:
            f = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=data)
            with os.fdopen(f, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > maximum or info.st_nlink != 1:
                    raise ValueError('Invalid server data file')
                raw = stream.read(maximum+1)
                if len(raw) > maximum:
                    raise ValueError('Server data file too large')
                return raw
        finally:
            os.close(data)
    finally:
        os.close(fd)


def properties(root):
    return parse_properties(read_data_file(root, 'server.properties'))


def apply(root, changes):
    changes = validate(changes)
    values = properties(root)
    values.update(changes)
    # Never re-enable a management listener or weaken account authentication.
    values.update({'online-mode': 'true', 'enable-rcon': 'false', 'enable-query': 'false',
                   'management-server-enabled': 'false', 'enable-jmx-monitoring': 'false',
                   'allow-inbound-script-debugging': 'false', 'allow-outbound-script-debugging': 'false'})
    data = root/'data'
    fd, filename = tempfile.mkstemp(prefix='.properties-', dir=data)
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as f:
            os.fchmod(f.fileno(), 0o640)
            f.write('# Managed by AdaptiveDeploy\n')
            for k, v in values.items():
                f.write(escape(k, True)+'='+escape(v)+'\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(filename, data/'server.properties')
    finally:
        Path(filename).unlink(missing_ok=True)


def public_properties(root):
    values = properties(root)
    # Unknown/mod-specific keys and possible credentials are not leaked through a generic editor.
    editable = schema()
    readable = {'server-port','server-ip','online-mode','enable-rcon','enable-query','query.port',
                'rcon.port','level-name','management-server-enabled','enable-jmx-monitoring',
                'allow-inbound-script-debugging','allow-outbound-script-debugging','resource-pack-id'}
    return {k: (v[:4096] if k in editable or k in readable else None) for k,v in values.items()
            if len(k) <= 160 and not any(ord(c)<32 for c in k)}


def whitelist(root):
    try:
        rows = json.loads(read_data_file(root, 'whitelist.json'))
    except FileNotFoundError:
        return []
    if not isinstance(rows,list):
        raise ValueError('Invalid whitelist')
    return sorted({x['name'] for x in rows[:2000] if isinstance(x,dict) and isinstance(x.get('name'),str)
                   and re.fullmatch(r'[A-Za-z0-9_]{1,16}',x['name'])})
