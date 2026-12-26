import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).parent


class Hub:
    """An agentctl installation in a temporary directory, with fake agents."""

    def __init__(self, tmp: Path):
        self.tmp, self.root = tmp, tmp / 'home/agents'
        fake = tmp / 'claude'
        fake.write_text(f'#!/bin/sh\nexec {sys.executable} {HERE / "fake_claude.py"} "$@"\n')
        fake.chmod(0o755)
        api = tmp / 'agentapi'
        api.write_text(f'#!/bin/sh\n[ -e {tmp}/api-down ] && exit 1\nprintf "%s\\n" "$3" >> {tmp}/pushed\n')
        api.chmod(0o755)
        self.config = tmp / 'config.toml'
        self.config.write_text(f'[hub]\nhome = "{tmp}/home"\n[agents]\nprojects_dir = "{tmp}/code"\n')
        env = {k: v for k, v in os.environ.items() if not k.startswith(('ANTIGRAVITY', 'AGENTCTL', 'POCKET_FLEET'))}
        self.env = env | {'POCKET_FLEET_CONFIG': str(self.config), 'AGENTCTL_CLAUDE': str(fake), 'AGENTCTL_CODEX': str(fake),
                          'AGENTCTL_AGENTAPI': str(api), 'PYTHONPATH': str(HERE.parent / 'src')}

    def __call__(self, *args, stdin='', conversation=None, ok=True):
        env = self.env | ({'ANTIGRAVITY_CONVERSATION_ID': conversation, 'ANTIGRAVITY_LS_ADDRESS': 'x'} if conversation else {})
        r = subprocess.run([sys.executable, '-m', 'pocket_fleet.agentctl', *args], input=stdin, capture_output=True, text=True, env=env, timeout=40)
        if ok is not None:
            assert (r.returncode == 0) == ok, r.stdout + r.stderr
        return r.stdout + r.stderr

    def project(self, name='demo') -> str:
        p = self.tmp / name
        p.mkdir(exist_ok=True)
        return str(p)

    def tasks(self) -> list[dict]:
        return sorted((json.loads(p.read_text()) for p in self.root.glob('*/task.json')), key=lambda d: d['created'])

    def until(self, check, seconds=15):
        end = time.time() + seconds
        while time.time() < end:
            if value := check():
                return value
            time.sleep(.1)
        raise AssertionError(f'timed out; tasks: {self.tasks()}')


@pytest.fixture
def hub(tmp_path):
    h = Hub(tmp_path)
    yield h
    for t in h.tasks():
        if t['state'] in ('queued', 'running', 'waiting'):
            h('stop', t['id'], ok=None)
