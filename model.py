import re
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator

SLOTS = ('telegram', 'website', 'minecraft')
CONFIG = Path('/etc/adaptive-engine/config.json')
CONTROL = Path('/var/lib/adaptive-engine/control')
WORK = Path('/var/lib/adaptive-workloads')
JOBS = Path('/var/lib/adaptive-engine/jobs')
HEX = re.compile(r'^[0-9a-f]{40,64}$')

class Deploy(BaseModel):
    model_config = ConfigDict(extra='forbid')
    slot: Literal['telegram', 'website', 'minecraft']
    repo: str = Field(default='', max_length=300)
    branch: str = Field(default='main', max_length=100)
    entry: str = Field(default='main.py', max_length=160)
    env: dict[str, str] = Field(default_factory=dict, max_length=40)
    accept_eula: bool = False
    minecraft_version: str | None = Field(default=None, pattern=r"^[0-9][A-Za-z0-9._-]{0,39}$")
    port: int | None = Field(default=None, ge=1024, le=65535)
    @field_validator('branch')
    @classmethod
    def valid_branch(cls, v):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._/-]*',v) or '..' in v or '//' in v or v.endswith(('/', '.', '.lock')) or any(p.startswith('.') for p in v.split('/')):
            raise ValueError('Invalid branch')
        return v
    @field_validator('entry')
    @classmethod
    def valid_entry(cls, v):
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_./-]*\.py',v) or any(p in ('..','.','') for p in v.split('/')):
            raise ValueError('Invalid Python entry')
        return v
    @field_validator('env')
    @classmethod
    def valid_env(cls, v):
        if any(not re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}',k) or len(x)>4096 or '\x00' in x for k,x in v.items()):
            raise ValueError('Invalid environment')
        return v

def authorize(req, cfg):
    slot = cfg[req.slot]
    if not slot.get('enabled'): raise ValueError('Slot disabled by administrator')
    if req.slot == 'minecraft':
        if req.repo or req.env or not req.accept_eula: raise ValueError('Minecraft needs EULA acceptance, no repository or environment')
        from minecraft import selected_port
        selected_port(req, slot)
    elif req.repo not in slot['repos'] or not re.fullmatch(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?',req.repo):
        raise ValueError('Repository is not approved')
    if req.slot != 'minecraft' and (req.minecraft_version is not None or req.port is not None): raise ValueError('Minecraft-only parameters')
    if not set(req.env).issubset(slot.get('env_keys',[])): raise ValueError('Environment key not approved')
    if any(k in {'PATH','HOME','PORT','HOST','NODE_OPTIONS','NODE_PATH','PYTHONPATH','PYTHONHOME','BASH_ENV','ENV','SHELLOPTS','GIT_CONFIG','GIT_DIR','GIT_WORK_TREE'} or k.startswith(('LD_','DYLD_','GIT_','PIP_','NPM_','JAVA_','PYTHON','SYSTEMD_')) for k in req.env):
        raise ValueError('Reserved environment key')
