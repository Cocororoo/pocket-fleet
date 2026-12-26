"""Settings shared by agentctl and pcctl.

Everything that describes *your* machines lives in one TOML file outside the repository:
$POCKET_FLEET_CONFIG, or ~/.config/pocket-fleet/config.toml. See examples/config.toml.
"""
from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path

HOME = Path.home()


class ConfigError(Exception):
    pass


def config_path() -> Path:
    return Path(os.environ.get('POCKET_FLEET_CONFIG') or HOME / '.config/pocket-fleet/config.toml').expanduser()


def load() -> dict:
    """The whole file, or {} when there is none. A broken file is an error, never silently ignored."""
    p = config_path()
    try:
        return tomllib.loads(p.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f'{p} is not valid TOML: {e}') from e


def base_dir() -> Path:
    """Runtime state (tasks, leases, logs). Never inside the repository."""
    raw = os.environ.get('POCKET_FLEET_HOME') or load().get('hub', {}).get('home') or HOME / '.local/share/pocket-fleet'
    return Path(raw).expanduser()


WORKER_DEFAULTS = {
    'host_key_alias': '',
    'ipv4': '',
    'mac': '',
    'wake_interface': 'en0',
    'wsl': True,
    'gpu_power_limit_w': 0.0,
    'protected_processes': '',
    'groups': {'gpu': 1, 'cpu': 2, 'io': 2, 'wsl': 1, 'default': 4},
}


def worker() -> dict:
    """The [worker] table, checked, with defaults filled in."""
    raw = load().get('worker')
    if not raw:
        raise ConfigError(f'No [worker] section in {config_path()}. Copy examples/config.toml there and fill it in.')
    w = WORKER_DEFAULTS | raw
    w['groups'] = WORKER_DEFAULTS['groups'] | raw.get('groups', {})
    for key in ('name', 'ssh_host', 'node_dir'):
        if not w.get(key):
            raise ConfigError(f'[worker] {key} is required in {config_path()}.')
    if not re.match(r'^[A-Za-z]:\\', w['node_dir']):
        raise ConfigError(r"[worker] node_dir must be an absolute Windows path such as 'C:\Users\me\AppData\Local\PocketFleet'.")
    w['mac'] = re.sub(r'[^0-9a-f]', '', w['mac'].lower())
    if w['mac'] and len(w['mac']) != 12:
        raise ConfigError('[worker] mac must have 12 hex digits.')
    if w['protected_processes']:
        try:
            re.compile(w['protected_processes'])
        except re.error as e:
            raise ConfigError(f'[worker] protected_processes is not a valid regular expression: {e}') from e
    return w
