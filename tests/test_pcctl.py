import argparse
import json

import pytest

from pocket_fleet import config, pcctl

CONFIG = r"""
[hub]
home = "{home}"
[worker]
name = "TEST-PC"
ssh_host = "me@192.0.2.10"
ipv4 = "192.0.2.10"
mac = "00:00:5E:00:53:01"
node_dir = 'C:\Users\me\PocketFleet'
gpu_power_limit_w = 200
"""


@pytest.fixture(autouse=True)
def worker(tmp_path, monkeypatch):
    path = tmp_path / 'config.toml'
    path.write_text(CONFIG.replace('{home}', str(tmp_path / 'home')))
    monkeypatch.setenv('POCKET_FLEET_CONFIG', str(path))
    pcctl.configure()
    monkeypatch.setattr(pcctl.time, 'sleep', lambda _s: None)
    return path


def test_configure():
    assert pcctl.WSL_JOBS_DIR == '/mnt/c/Users/me/PocketFleet/jobs'
    assert pcctl.WIN_MAC == '00005e005301'
    assert pcctl.DEFAULT_GROUP_LIMITS['gpu'] == 1


@pytest.mark.parametrize('old, new', [
    ('name = "TEST-PC"', ''),
    ('00:00:5E:00:53:01', '00:00'),
    (r'C:\Users\me\PocketFleet', '/home/me'),
    ('gpu_power_limit_w = 200', "protected_processes = '('"),
])
def test_bad_config_is_refused(worker, old, new):
    worker.write_text(worker.read_text().replace(old, new))
    with pytest.raises(config.ConfigError):
        config.worker()


def gpu_csv(util, watts, n=20):
    return '\n'.join(f't, {util}, 10, {watts}, 4000, 60' for _ in range(n))


@pytest.mark.parametrize('util, watts, flagged', [
    (97, 110, False),   # fully busy below the power limit is normal for ray tracing
    (40, 80, True),     # always a little busy, never working hard
    (3, 30, True),      # idle
    (60, 150, False),
])
def test_underutilisation(util, watts, flagged):
    t = pcctl.summarize_telemetry(gpu_csv(util, watts), 't,12.5,8192', 60, 'gpu', 30)
    assert t['underutilized'] is flagged
    assert t['gpu_power_pct'] == watts / 2 and t['items_per_min'] == 30 and t['ram_free_min_gb'] == 8


def test_power_is_left_out_without_a_limit(monkeypatch):
    monkeypatch.setattr(pcctl, 'GPU_POWER_LIMIT_W', 0.0)
    t = pcctl.summarize_telemetry(gpu_csv(97, 110), '', 60, 'gpu')
    assert 'gpu_power_pct' not in t and t['underutilized'] is False


def submit_dag(tmp_path, monkeypatch, steps):
    sent = []
    monkeypatch.setattr(pcctl, 'launch_bg_jobs', lambda specs: sent.extend(specs) or specs)
    f = tmp_path / 'dag.json'
    f.write_text(json.dumps({'name': 'd', 'steps': steps}))
    pcctl.cmd_dag(argparse.Namespace(dag_cmd='submit', file=str(f)))
    return sent


def test_dag_is_sent_in_dependency_order(tmp_path, monkeypatch):
    sent = submit_dag(tmp_path, monkeypatch, [
        {'name': 'mux', 'after': ['render'], 'command': 'c'},
        {'name': 'render', 'after': ['smoke'], 'command': 'b', 'group': 'gpu'},
        {'name': 'smoke', 'command': 'a'}])
    assert [s['step_name'] for s in sent] == ['smoke', 'render', 'mux']
    assert sent[2]['after'] == [sent[1]['id']] and sent[1]['priority'] == 'BelowNormal'
    assert [s['id'] for s in sent] == sorted(s['id'] for s in sent)  # queue order on the PC is by id


@pytest.mark.parametrize('steps', [
    [{'name': 'a', 'after': ['b'], 'command': 'x'}, {'name': 'b', 'after': ['a'], 'command': 'x'}],
    [{'name': 'a', 'after': ['nope'], 'command': 'x'}],
    [{'name': 'a', 'command': 'x'}, {'name': 'a', 'command': 'x'}],
    [{'name': 'a'}],
])
def test_bad_dag_is_refused(tmp_path, monkeypatch, steps):
    with pytest.raises(ValueError):
        submit_dag(tmp_path, monkeypatch, steps)


def wait(monkeypatch, rounds, *flags, step=30):
    """Run cmd_wait against scripted job states; every poll advances the clock by `step` seconds."""
    clock, rounds = [0.0], list(rounds)
    monkeypatch.setattr(pcctl.time, 'monotonic', lambda: clock[0])

    def details(ids, **_kw):
        clock[0] += step
        now = rounds.pop(0) if len(rounds) > 1 else rounds[0]
        return [{'id': i, 'job': {'group': 'gpu'}, 'exit_code': None, 'log_tail': '', 'progress_count': None} | now for i in ids]

    monkeypatch.setattr(pcctl, '_fetch_job_details', details)
    monkeypatch.setattr(pcctl, 'remote_ps', lambda *_a, **_k: rounds[0].get('gpu', '95, 180'))
    res, code = pcctl.cmd_wait(pcctl.build_parser().parse_args(['wait', 'job-1', *flags]))
    return res['reason'], code


RUN = {'state': 'running'}


@pytest.mark.parametrize('rounds, flags, expected', [
    ([RUN, {'state': 'finished', 'exit_code': 0}], [], ('all_finished', 0)),
    ([RUN, {'state': 'finished', 'exit_code': 3}], [], ('job_failed', 1)),
    ([{'state': 'dependency_failed', 'exit_code': 125}], [], ('job_failed', 1)),
    ([RUN | {'log_tail': 'x\nCUDA error: y'}], [], ('log_error_pattern', 2)),
    ([RUN | {'gpu': '2, 20'}], [], ('gpu_underutilized', 3)),
    ([RUN | {'progress_count': 5}], [], ('progress_stalled', 4)),
    ([RUN], ['--max-wait', '100'], ('max_wait_reached', 124)),
])
def test_wait_outcomes(monkeypatch, rounds, flags, expected):
    assert wait(monkeypatch, rounds, *flags) == expected


def test_a_launch_is_never_repeated(monkeypatch):
    calls = []

    def ssh(cmd, **_kw):
        if '-O' not in cmd:
            calls.append(cmd)
        return argparse.Namespace(returncode=255, stdout=b'', stderr=b'connection reset')

    monkeypatch.setattr(pcctl.subprocess, 'run', ssh)
    for retry, attempts in ((True, 2), (False, 1)):
        calls.clear()
        with pytest.raises(RuntimeError):
            pcctl.remote_ps('1', retry=retry)
        assert len(calls) == attempts


def test_leases_expire():
    past, future = '2000-01-01T00:00:00+00:00', '2999-01-01T00:00:00+00:00'
    pcctl.with_lease_lock(lambda d: (d['leases'].extend([{'id': 'a', 'expires_at': past}, {'id': 'b', 'expires_at': future}]), True))
    assert [x['id'] for x in pcctl.get_active_leases()['leases']] == ['b']


def test_release_leaves_a_pc_the_user_started_alone(monkeypatch):
    monkeypatch.setattr(pcctl, 'device_info', lambda: pytest.fail('must not even ask'))
    res = pcctl.cmd_release(pcctl.build_parser().parse_args(['release', '--all']))
    assert res['shutdown_action'] == 'none' and res['shutdown_reason'] == 'not_auto_woken_preserve_user_session'


def test_power_off_refuses_while_something_runs(monkeypatch):
    monkeypatch.setattr(pcctl, 'device_info', lambda: {'online': True})
    monkeypatch.setattr(pcctl, 'query_remote_telemetry', lambda: {'protected_processes': [{'Name': 'x'}]})
    monkeypatch.setattr(pcctl, 'immediate_shutdown_and_confirm', lambda: pytest.fail('shut down'))
    assert pcctl.cmd_power(argparse.Namespace(action='off', force_leases=False))['refused'] is True


def test_sync_excludes():
    pats = pcctl.DEFAULT_SYNC_EXCLUDES
    assert pcctl._sync_excluded('a/.git', pats) and pcctl._sync_excluded('x/y.pyc', pats)
    assert not pcctl._sync_excluded('src/main.py', pats)
