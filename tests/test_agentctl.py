import json
import subprocess
import sys
import time

import pytest


def hook(hub, kind, payload):
    return json.loads(hub('_hook', kind, stdin=json.dumps(payload)))


def test_run_wait_and_continue_in_the_same_session(hub):
    hub('run', 'cc', '-t', 'first', '-d', hub.project(), 'write a file')
    assert 'session-0001 did: write a file' in hub('wait', 'last')
    hub('send', 'last', 'now a second one')
    assert 'session-0001 did: now a second one' in hub('wait', 'last')
    assert len(hub.tasks()) == 1


def test_message_reaches_a_running_task(hub):
    hub('run', 'cc', '-t', 'busy', '-d', hub.project(), 'SLEEP first')
    hub.until(lambda: hub.tasks()[0].get('activity'))
    assert 'after the current step' in hub('send', 'last', 'and this')
    assert 'did: and this' in hub('wait', 'last')  # the report answers the newest message
    assert len(list(hub.root.glob('*/sent/*.json'))) == 2 and len(hub.tasks()) == 1


def test_one_writer_per_workspace(hub):
    project = hub.project()
    hub('run', 'cc', '-t', 'busy', '-d', project, 'SLEEP')
    (hub.tmp / 'demo/sub').mkdir()
    for path in (project, project + '/sub'):
        assert 'is working in' in hub('run', 'cc', '-t', 'other', '-d', path, 'x', ok=False)
    hub('run', 'cc', '-t', 'elsewhere', '-d', hub.project('other'), 'x')


def test_failure_is_reported(hub):
    hub('run', 'cc', '-t', 'bad', '-d', hub.project(), 'FAIL')
    assert 'it broke' in hub('wait', 'last', ok=False)
    assert hub.tasks()[0]['state'] == 'failed'


def test_stop_keeps_the_session(hub):
    hub('run', 'cc', '-t', 'long', '-d', hub.project(), 'SLEEP')
    hub.until(lambda: hub.tasks()[0].get('session'))
    hub('stop', 'last')
    assert hub.tasks()[0]['state'] == 'stopped'
    hub('send', 'last', 'go on')
    assert 'did: go on' in hub('wait', 'last')


def test_codex_needs_a_reason_and_a_known_cost(hub):
    assert '--reason' in hub('run', 'codex', '-t', 'x', '-d', hub.project(), 'x', ok=False)
    assert 'unknown' in hub('run', 'codex', '--reason', 'user', '-t', 'x', '-d', hub.project(), 'x', ok=False)
    assert hub.tasks() == []


def test_report_is_pushed_to_the_owner(hub):
    hub('run', 'cc', '-t', 'mine', '-d', hub.project(), 'x', conversation='conv-A')
    hub.until(lambda: hub.tasks()[0].get('notified'))
    assert (hub.tmp / 'pushed').read_text().strip() == 'conv-A'


def test_task_without_a_conversation_leaves_nothing_pending(hub):
    hub('run', 'cc', '-t', 'app', '-d', hub.project(), 'x')
    hub('wait', 'last')
    time.sleep(.5)
    assert hub.tasks()[0]['notified'] is None
    assert hook(hub, 'turn', {'conversationId': 'anyone'}) == {}


@pytest.fixture
def undelivered(hub):
    """A finished task whose push failed."""
    (hub.tmp / 'api-down').touch()
    hub('run', 'cc', '-t', 'lost push', '-d', hub.project(), 'x', conversation='conv-A')
    hub('wait', 'last')
    task = hub.until(lambda: hub.tasks()[0].get('noticed') and hub.tasks()[0])
    path = hub.root / task['id'] / 'task.json'
    path.write_text(json.dumps(json.loads(path.read_text()) | {'noticed': time.time() - 60}))
    return hub


def test_missed_report_is_delivered_once_on_the_next_turn(undelivered):
    first = hook(undelivered, 'turn', {'conversationId': 'conv-B'})
    assert 'lost push' in json.dumps(first)
    assert hook(undelivered, 'turn', {'conversationId': 'conv-B'}) == {}


def test_scheduled_run_does_not_swallow_a_report(undelivered):
    p = subprocess.Popen([sys.executable, '-m', 'pocket_fleet.agentctl', 'unattended', '--', 'sleep', '30'], env=undelivered.env, start_new_session=True)
    try:
        undelivered.until(lambda: list((undelivered.root / 'unattended').glob('*.lock')))
        time.sleep(.3)
        assert hook(undelivered, 'turn', {'conversationId': 'scheduled'}) == {}
        assert 'lost push' in json.dumps(hook(undelivered, 'turn', {'rootConversationId': 'conv-A'}))
    finally:
        subprocess.run(['pkill', '-g', str(p.pid)])
        p.wait()


def test_a_crashed_scheduled_run_blocks_nothing(undelivered):
    (undelivered.root / 'unattended').mkdir()
    (undelivered.root / 'unattended/1.lock').touch()
    assert hook(undelivered, 'turn', {}) != {}


@pytest.mark.parametrize('command, denied', [
    ('claude -p "do it"', True),
    ('cd x && codex exec "do it"', True),
    ('nohup claude --resume abc', True),
    ('agentctl run cc -t x', False),
    ('claude --help', False),
    ('grep codex exec.log', False),
    ("cat > notes <<'EOF'\nclaude -p\nEOF", False),
])
def test_guard_hook(hub, command, denied):
    out = hook(hub, 'tool', {'toolCall': {'args': {'CommandLine': command}}})
    assert (out.get('decision') == 'deny') == denied


def test_hook_survives_garbage_and_a_broken_config(hub):
    assert hub('_hook', 'turn', stdin='not json').strip() == '{}'
    hub.config.write_text('[hub')
    assert hub('_hook', 'turn', stdin='{}').strip() == '{}'
    assert 'not valid TOML' in hub('list', ok=False)


def test_chinese_messages(hub):
    hub.config.write_text(hub.config.read_text().replace('[hub]', '[hub]\nlanguage = "zh"'))
    assert '没有任务' in hub('list')
