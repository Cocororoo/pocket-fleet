"""The repository describes no real machine: every address in it must be a documentation example."""
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).parent.parent
RULES = {
    'home directory': r'/(?:Users|home)/(?!me\b|you\b)[a-z]\w+|(?i:C:\\+Users\\+)(?!me\b)\w+',
    'private address': r'\b(?:192\.168|10\.\d+|172\.(?:1[6-9]|2\d|3[01]))\.\d+\.\d+\b|\bfe80:',
    'network card': r'\b(?!00:00:5e:00:53)(?:[0-9a-f]{2}:){5}[0-9a-f]{2}\b',
    'credential': r'\b(?:sk-[\w-]{20,}|gh[pousr]_\w{20,}|github_pat_\w+)|-----BEGIN [A-Z ]*PRIVATE KEY',
    'e-mail': r'\b[\w.+-]+@(?!users\.noreply|example\.)[\w-]+\.(?:com|net|org|cn)\b',
}


def test_no_private_data():
    files = subprocess.run(['git', 'ls-files', '-co', '--exclude-standard'], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split('\n')
    found = []
    for name in filter(None, files):
        if name == 'tests/test_no_private_data.py' or not (ROOT / name).is_file():
            continue
        for number, line in enumerate((ROOT / name).read_text(encoding='utf-8').splitlines(), 1):
            found += [f'{name}:{number}: {kind}' for kind, rule in RULES.items() if re.search(rule, line, re.I if kind == 'network card' else 0)]
    assert not found, '\n'.join(found)
