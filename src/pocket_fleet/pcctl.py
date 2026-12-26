"""pcctl - use a Windows PC on the same LAN as a headless compute worker.

No daemon on either side: Wake-on-LAN to start the PC, key-authenticated OpenSSH (one
multiplexed connection) to control it, and detached PowerShell runners that queue, measure and
record every job on the PC itself, so jobs outlive the connection and the hub.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import fcntl
import fnmatch
import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from pocket_fleet import config as settings

BASE = STATE_DIR = LEASES_FILE = Path()
DEVICE_NAME = WIN_SSH_HOST = WIN_HOSTKEY_ALIAS = WIN_IPV4 = WIN_MAC = WAKE_INTERFACE = PROTECTED = ''
WIN_NODE_DIR = WIN_JOBS_DIR = WSL_JOBS_DIR = WIN_SHUTDOWN_MARKER = WIN_GROUPS_FILE = ''
DEFAULT_GROUP_LIMITS: dict[str, int] = {}
GPU_POWER_LIMIT_W = 0.0
HAS_WSL = True


def configure() -> None:
    """Fill the names above from the config file."""
    global BASE, STATE_DIR, LEASES_FILE, DEVICE_NAME, WIN_SSH_HOST, WIN_HOSTKEY_ALIAS, WIN_IPV4, WIN_MAC, WAKE_INTERFACE, PROTECTED
    global WIN_NODE_DIR, WIN_JOBS_DIR, WSL_JOBS_DIR, WIN_SHUTDOWN_MARKER, WIN_GROUPS_FILE, DEFAULT_GROUP_LIMITS, GPU_POWER_LIMIT_W, HAS_WSL
    w = settings.worker()
    BASE = settings.base_dir()
    STATE_DIR = BASE / 'state'
    LEASES_FILE = STATE_DIR / 'leases.json'
    DEVICE_NAME, WIN_SSH_HOST, WIN_HOSTKEY_ALIAS = w['name'], w['ssh_host'], w['host_key_alias']
    WIN_IPV4, WIN_MAC, WAKE_INTERFACE, PROTECTED = w['ipv4'], w['mac'], w['wake_interface'], w['protected_processes']
    WIN_NODE_DIR = w['node_dir'].rstrip('\\')
    WIN_JOBS_DIR = WIN_NODE_DIR + r'\jobs'
    WSL_JOBS_DIR = f'/mnt/{WIN_NODE_DIR[0].lower()}/' + WIN_NODE_DIR[3:].replace('\\', '/') + '/jobs'
    WIN_SHUTDOWN_MARKER = WIN_NODE_DIR + r'\shutdown_when_idle.json'
    WIN_GROUPS_FILE = WIN_NODE_DIR + r'\groups.json'
    DEFAULT_GROUP_LIMITS, GPU_POWER_LIMIT_W, HAS_WSL = w['groups'], float(w['gpu_power_limit_w']), w['wsl']


# Windows reuses PIDs, above all after a reboot: a job is alive only if its PID is still the
# powershell runner started when the job was. Anything else is a stranger and must not be killed.
JOB_PROCESS_PS = r'''function Get-JobProcess($m) {
  if (!$m.pid) { return $null }
  $p = Get-Process -Id $m.pid -ErrorAction SilentlyContinue
  if (!$p -or $p.ProcessName -ne 'powershell') { return $null }
  try { if ([math]::Abs(($p.StartTime - [DateTimeOffset]::Parse([string]$m.started_at).LocalDateTime).TotalSeconds) -gt 120) { return $null } } catch { return $null }
  return $p
}
'''
DEFAULT_SYNC_EXCLUDES = ['.git', '__pycache__', '.DS_Store', '*.pyc', '.pytest_cache', '.mypy_cache']
DEFAULT_FAIL_PATTERN = r'Traceback \(most recent call last\)|CUDA error|OPTIX_ERROR|[Oo]ut of memory|System is out of GPU memory|Segmentation fault|EXCEPTION_ACCESS_VIOLATION'
JOB_ID_RE = re.compile(r'^job-[0-9A-Za-z_-]+$')
WIN_PATH_RE = re.compile(r'^[A-Za-z]:[\\/]')


def now_dt() -> dt.datetime:
    return dt.datetime.now().astimezone()


def now_iso() -> str:
    return now_dt().isoformat()


def emit(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


def psquote(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def protected_ps() -> str:
    """PowerShell expression listing processes that must not be disturbed."""
    if not PROTECTED:
        return '@()'
    return (f"@(Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -match {psquote(PROTECTED)} }} | "
            "Select-Object ProcessId, Name)")


def ensure_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)


def ctrl_socket_path() -> str:
    # Keep ControlPath very short (<104 bytes on macOS even with ssh's random temp suffix)
    return f'/tmp/pocket-fleet-{os.getuid()}.sock'


def ssh_base_args() -> list[str]:
    ensure_dirs()
    ctrl_path = ctrl_socket_path()
    return [
        '/usr/bin/ssh',
        '-o', 'BatchMode=yes',
        '-o', 'ConnectTimeout=8',
        '-o', 'ConnectionAttempts=1',
        '-o', 'ServerAliveInterval=10',
        '-o', 'ServerAliveCountMax=2',
        '-o', 'StrictHostKeyChecking=yes',
        *(['-o', f'HostKeyAlias={WIN_HOSTKEY_ALIAS}'] if WIN_HOSTKEY_ALIAS else []),
        '-o', 'LogLevel=ERROR',
        '-o', 'ControlMaster=auto',
        '-o', f'ControlPath={ctrl_path}',
        '-o', 'ControlPersist=300',
    ]


def close_ssh_master() -> None:
    ctrl_path = ctrl_socket_path()
    try:
        subprocess.run(
            ['/usr/bin/ssh', '-O', 'exit', '-o', f'ControlPath={ctrl_path}', WIN_SSH_HOST],
            capture_output=True,
            timeout=5,
        )
    except Exception:
        pass
    try:
        p = Path(ctrl_path)
        if p.exists() or p.is_socket():
            p.unlink(missing_ok=True)
    except Exception:
        pass


def remote_ps(script: str, timeout: int = 60, retry: bool = True) -> str:
    """Run PowerShell on the worker. Pass retry=False for scripts that must not run twice."""
    preamble = (
        "$ErrorActionPreference='Stop';"
        "$ProgressPreference='SilentlyContinue';"
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
        f"if($env:COMPUTERNAME -ne {psquote(DEVICE_NAME)}){{throw 'Wrong computer'}};"
    )
    full = preamble + (JOB_PROCESS_PS if 'Get-JobProcess' in script else '') + script
    encoded = base64.b64encode(full.encode('utf-16le')).decode()
    use_stdin = len(encoded) > 5000
    stdin_bytes: bytes | None = None
    if use_stdin:
        stdin_bytes = base64.b64encode(full.encode('utf-8'))
    last_err = ''
    for attempt in range(2):
        if use_stdin:
            cmd = ssh_base_args() + [
                '-T',
                WIN_SSH_HOST,
                'powershell.exe -NoLogo -NoProfile -NonInteractive -Command "$__b=[Console]::In.ReadToEnd().Trim(); Invoke-Expression ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($__b)))"',
            ]
        else:
            cmd = ssh_base_args() + [
                WIN_SSH_HOST,
                'powershell.exe -NoLogo -NoProfile -NonInteractive -EncodedCommand ' + encoded,
            ]
        res = subprocess.run(cmd, input=stdin_bytes, capture_output=True, timeout=timeout)
        out = res.stdout.decode('utf-8-sig', errors='replace').strip()
        if res.returncode == 0:
            return out
        err = res.stderr.decode('utf-8', errors='replace').strip()
        last_err = f'Remote PowerShell failed (exit {res.returncode}): {err}\n{out}'.strip()
        # Auto-heal stale SSH ControlMaster socket on transport failure (exit 255)
        if res.returncode == 255 and attempt == 0:
            close_ssh_master()
            if retry:
                continue
        break
    raise RuntimeError(last_err)


def remote_wsl(command: str, workdir: str | None = None, timeout: int = 120) -> dict:
    require_wsl()
    inner = 'set -euo pipefail\n'
    if workdir:
        inner += f'mkdir -p {json.dumps(workdir)} && cd {json.dumps(workdir)}\n'
    inner += command + '\n'
    b64 = base64.b64encode(inner.encode('utf-8')).decode()
    # Run via bash -lc decoding the base64 script to avoid all Windows/WSL quoting bugs.
    # Use ErrorActionPreference=Continue so normal stderr from wsl tools (git/pip/ffmpeg) does not abort PowerShell.
    ps = (
        "$ErrorActionPreference='Continue';"
        f"$b64='{b64}';"
        "$out = & wsl.exe -- bash -lc \"printf '%s' '$b64' | base64 -d | bash\" 2>&1 | Out-String;"
        "$code = if($null -eq $LASTEXITCODE){0}else{$LASTEXITCODE};"
        "[ordered]@{exit_code=$code; output=$out} | ConvertTo-Json -Depth 4 -Compress"
    )
    raw = remote_ps(ps, timeout=timeout)
    return json.loads(raw)


def require_wsl() -> None:
    if not HAS_WSL:
        raise RuntimeError('This worker has wsl = false; use --target win')


def device_info() -> dict:
    """Is the PC's SSH server answering? Reads the banner, because some proxies accept any TCP connection."""
    conf = subprocess.run(['/usr/bin/ssh', '-G', WIN_SSH_HOST], capture_output=True, text=True, timeout=10).stdout
    opts = dict(line.split(' ', 1) for line in conf.splitlines() if ' ' in line)
    online = False
    try:
        with socket.create_connection((opts.get('hostname', ''), int(opts.get('port', 22))), timeout=4) as sock:
            online = sock.recv(4) == b'SSH-'
    except OSError:
        pass
    return {'at': now_iso(), 'name': DEVICE_NAME, 'online': online}


def send_magic_packet() -> dict:
    if not (WIN_MAC and WIN_IPV4):
        raise RuntimeError(f'{DEVICE_NAME} is offline and cannot be woken: set mac and ipv4 in the config file')
    address = subprocess.check_output(['/usr/sbin/ipconfig', 'getifaddr', WAKE_INTERFACE], text=True).strip()
    mask = subprocess.check_output(['/usr/sbin/ipconfig', 'getoption', WAKE_INTERFACE, 'subnet_mask'], text=True).strip()
    net = ipaddress.IPv4Network(f'{address}/{mask}', strict=False)
    if ipaddress.IPv4Address(WIN_IPV4) not in net:
        raise RuntimeError(f'{WAKE_INTERFACE} ({address}) is not on the LAN of {DEVICE_NAME} ({WIN_IPV4}); Wake-on-LAN is unavailable')
    arp = subprocess.run(['/usr/sbin/arp', '-n', WIN_IPV4], capture_output=True, text=True).stdout.lower()
    if ' at ' in arp and '(incomplete)' not in arp:
        observed = arp.split(' at ', 1)[1].split()[0]
        normalized = ''.join(part.zfill(2) for part in observed.split(':'))
        if normalized != WIN_MAC:
            raise RuntimeError(f'LAN IP {WIN_IPV4} resolved to unexpected MAC {observed}')
    payload = bytes.fromhex('ff' * 6 + WIN_MAC * 16)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind((address, 0))
        for _ in range(3):
            sock.sendto(payload, (str(net.broadcast_address), 9))
    return {'source': address, 'broadcast': str(net.broadcast_address), 'mac': WIN_MAC}


def ensure_awake(timeout_sec: int = 300) -> tuple[dict, bool, dict | None]:
    """Make sure the PC is on and is the right one. Returns (device_info, woken_now, wake_packet)."""
    info = device_info()
    woken_now = False
    packet = None
    if not info['online']:
        packet = send_magic_packet()
        woken_now = True
    deadline = time.monotonic() + timeout_sec
    last_err = None
    while time.monotonic() < deadline:
        try:
            info = device_info()
            if info['online']:
                ident = remote_ps('$env:COMPUTERNAME', timeout=15).strip()
                if ident == DEVICE_NAME:
                    return info, woken_now, packet
                raise RuntimeError(f'Unexpected SSH hostname: {ident}')
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            last_err = str(exc)
        time.sleep(8)
    raise RuntimeError(f'Timed out waiting for {DEVICE_NAME} SSH readiness; last error: {last_err}')


# ---------------------------------------------------------------------------
# Lease store (with file locking)
# ---------------------------------------------------------------------------

def _load_leases_unlocked() -> dict:
    if not LEASES_FILE.exists():
        return {'auto_woken': False, 'leases': []}
    try:
        data = json.loads(LEASES_FILE.read_text())
    except Exception:
        data = {'auto_woken': False, 'leases': []}
    now = now_dt()
    active = []
    for item in data.get('leases', []):
        try:
            exp = dt.datetime.fromisoformat(item['expires_at'])
            if exp > now:
                active.append(item)
        except Exception:
            continue
    data['leases'] = active
    if not active and not data.get('pending_shutdown_at'):
        data['auto_woken'] = False
    return data


def _save_leases_unlocked(data: dict) -> None:
    tmp = LEASES_FILE.with_suffix(f'.tmp.{os.getpid()}')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    tmp.replace(LEASES_FILE)


def with_lease_lock(fn):
    ensure_dirs()
    lock_path = STATE_DIR / 'leases.lock'
    with open(lock_path, 'a+') as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            data = _load_leases_unlocked()
            result, modified = fn(data)
            if modified:
                _save_leases_unlocked(data)
            return result
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def get_active_leases() -> dict:
    return with_lease_lock(lambda d: (d, False))


# ---------------------------------------------------------------------------
# Remote telemetry & job helpers
# ---------------------------------------------------------------------------

def query_remote_telemetry() -> dict:
    ps = f"""
$cs = Get-CimInstance Win32_ComputerSystem
$os = Get-CimInstance Win32_OperatingSystem
$nv = ''
try {{ $nv = (& nvidia-smi --query-gpu=name,memory.total,memory.free,utilization.gpu,power.draw,temperature.gpu --format=csv,noheader 2>$null | Out-String).Trim() }} catch {{}}
$protected = {protected_ps()}
$jobsDir = {psquote(WIN_JOBS_DIR)}
$runningJobs = @()
if (Test-Path -LiteralPath $jobsDir) {{
  foreach ($d in Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue) {{
    $metaPath = Join-Path $d.FullName 'meta.json'
    $exitPath = Join-Path $d.FullName 'exit_code.txt'
    if ((Test-Path -LiteralPath $metaPath) -and !(Test-Path -LiteralPath $exitPath)) {{
      $m = Get-Content -Raw -Encoding UTF8 -LiteralPath $metaPath | ConvertFrom-Json
      $p = Get-JobProcess $m
      if ($p) {{
        $stPath = Join-Path $d.FullName 'state.txt'
        $st = if (Test-Path -LiteralPath $stPath) {{ (Get-Content -Raw -LiteralPath $stPath).Trim() }} else {{ 'running' }}
        $grp = if ($m.PSObject.Properties['group'] -and $m.group) {{ $m.group }} else {{ 'unlimited' }}
        $runningJobs += [ordered]@{{ id=$m.id; pid=$m.pid; target=$m.target; group=$grp; state=$st; started_at=$m.started_at }}
      }}
    }}
  }}
}}
[ordered]@{{
  computer = $env:COMPUTERNAME
  ram_total_gb = [math]::Round($cs.TotalPhysicalMemory / 1GB, 1)
  ram_free_gb = [math]::Round($os.FreePhysicalMemory / 1MB, 1)
  console_user = $cs.UserName
  gpu = $nv
  protected_processes = $protected
  running_bg_jobs = $runningJobs
}} | ConvertTo-Json -Depth 5 -Compress
"""
    return json.loads(remote_ps(ps, timeout=30))


def cancel_pending_shutdown() -> None:
    try:
        remote_ps(
            'shutdown.exe /a 2>$null | Out-Null; $global:LASTEXITCODE=0;'
            f'Remove-Item -LiteralPath {psquote(WIN_SHUTDOWN_MARKER)} -Force -ErrorAction SilentlyContinue',
            timeout=15,
        )
    except Exception:
        pass


def schedule_grace_shutdown(seconds: int) -> dict:
    ps = f'shutdown.exe /s /t {int(seconds)} /c "PocketFleet: idle after compute release"; if($LASTEXITCODE -ne 0){{throw "shutdown schedule failed: $LASTEXITCODE"}}'
    remote_ps(ps, timeout=15)
    return {'scheduled': True, 'delay_seconds': int(seconds), 'at': now_iso()}


def immediate_shutdown_and_confirm() -> dict:
    transport_note = None
    try:
        remote_ps('shutdown.exe /s /t 0; if($LASTEXITCODE -ne 0){throw "Normal shutdown rejected"}', timeout=20)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        transport_note = str(exc)
    close_ssh_master()
    deadline = time.monotonic() + 150
    observations = []
    consecutive = 0
    while time.monotonic() < deadline:
        try:
            st = device_info()
            observations.append(st)
            consecutive = consecutive + 1 if not st['online'] else 0
            if consecutive >= 2:
                return {
                    'shutdown_confirmed': True,
                    'transport_note': transport_note,
                    'observations': observations[-2:],
                }
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            consecutive = 0
            observations.append({'at': now_iso(), 'error': str(exc)})
        time.sleep(10)
    raise RuntimeError(f'Shutdown not confirmed within 150s; observations={observations[-4:]}')


# ---------------------------------------------------------------------------
# Compute commands
# ---------------------------------------------------------------------------

def cmd_status(_args) -> dict:
    info = device_info()
    lease_state = get_active_leases()
    out = {
        'at': now_iso(),
        'device': info,
        'leases': lease_state['leases'],
        'auto_woken': lease_state.get('auto_woken', False),
    }
    if info['online']:
        try:
            out['telemetry'] = query_remote_telemetry()
            out['ssh_ready'] = True
        except Exception as exc:
            out['ssh_ready'] = False
            out['ssh_error'] = str(exc)
    return out


def cmd_acquire(args) -> dict:
    info, woken_now, packet = ensure_awake(timeout_sec=300)
    cancel_pending_shutdown()
    telemetry = query_remote_telemetry()
    protected_active = len(telemetry.get('protected_processes') or []) > 0
    if protected_active and not args.ignore_protected:
        return {
            'acquired': False,
            'reason': 'protected_processes_active',
            'message': 'Protected processes are running on the worker. Wait, or pass --ignore-protected if the user agrees.',
            'telemetry': telemetry,
        }

    lease_id = f"lease-{now_dt().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    expires = (now_dt() + dt.timedelta(minutes=args.ttl)).isoformat()

    def _add(data):
        if woken_now:
            data['auto_woken'] = True
        elif not data['leases']:
            data['auto_woken'] = False
        data.pop('pending_shutdown_at', None)
        entry = {
            'id': lease_id,
            'reason': args.reason,
            'created_at': now_iso(),
            'expires_at': expires,
            'woken_now': woken_now,
        }
        data['leases'].append(entry)
        return {'entry': entry, 'auto_woken': data['auto_woken'], 'active_count': len(data['leases'])}, True

    lease_res = with_lease_lock(_add)
    return {
        'acquired': True,
        'lease_id': lease_id,
        'auto_woken': lease_res['auto_woken'],
        'woken_now': woken_now,
        'wake_packet': packet,
        'active_leases': lease_res['active_count'],
        'protected_processes_active': protected_active,
        'telemetry': telemetry,
        'device': info,
    }


# ---------------------------------------------------------------------------
# Detached Job Runner, Queue, DAG, Telemetry & Event-Driven Wait (v2)
# ---------------------------------------------------------------------------

# Whole-machine CPU busy % between two readings of the cumulative idle counter.
# Win32_Processor.LoadPercentage read 8-23% while the real load was about 60% (2026-12-26), so do not use it.
CPU_BUSY_PS = r"""
function Get-CpuRaw { Get-CimInstance Win32_PerfRawData_PerfOS_Processor -Filter "Name='_Total'" | Select-Object PercentProcessorTime, Timestamp_Sys100NS }
function Get-CpuBusy($a, $b) {
  $dt = [double]$b.Timestamp_Sys100NS - [double]$a.Timestamp_Sys100NS
  if ($dt -le 0) { return $null }
  $idle = ([double]$b.PercentProcessorTime - [double]$a.PercentProcessorTime) / $dt
  [math]::Round([math]::Min(100.0, [math]::Max(0.0, 100.0 * (1 - $idle))), 1)
}
""".strip()

CPU_SAMPLER_PS = (r"""
param([int]$ParentPid, [string]$OutCsv)
$ErrorActionPreference = 'SilentlyContinue'
""" + CPU_BUSY_PS + r"""
$prev = Get-CpuRaw
Start-Sleep -Milliseconds 500
while (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue) {
  try {
    $cur = Get-CpuRaw
    $cpu = Get-CpuBusy $prev $cur
    $prev = $cur
    $os = Get-CimInstance Win32_OperatingSystem
    $freeMb = [math]::Round($os.FreePhysicalMemory / 1024, 1)
    $ts = Get-Date -Format 'yyyy-MM-ddTHH:mm:ss'
    [IO.File]::AppendAllText($OutCsv, "$ts,$cpu,$freeMb`n", [Text.UTF8Encoding]::new($false))
  } catch {}
  Start-Sleep -Seconds 2
}
""").strip()


def _parse_float(val: str) -> float | None:
    try:
        s = val.strip()
        if not s or s.lower() in ('[n/a]', 'n/a', 'nan', 'null'):
            return None
        return float(s)
    except Exception:
        return None


def summarize_telemetry(
    gpu_csv: str,
    cpu_csv: str,
    duration_s: float | None = None,
    group: str | None = None,
    progress_count: int | None = None,
) -> dict:
    if isinstance(gpu_csv, dict):
        gpu_csv = str(gpu_csv.get('value') or '')
    if isinstance(cpu_csv, dict):
        cpu_csv = str(cpu_csv.get('value') or '')
    gpu_utils: list[float] = []
    mem_utils: list[float] = []
    powers: list[float] = []
    vrams: list[float] = []
    temps: list[float] = []
    for line in (gpu_csv or '').splitlines():
        parts = [x.strip() for x in line.split(',')]
        if len(parts) < 5:
            continue
        u = _parse_float(parts[1])
        mu = _parse_float(parts[2])
        pw = _parse_float(parts[3])
        vr = _parse_float(parts[4])
        tp = _parse_float(parts[5]) if len(parts) > 5 else None
        if u is not None:
            gpu_utils.append(u)
        if mu is not None:
            mem_utils.append(mu)
        if pw is not None:
            powers.append(pw)
        if vr is not None:
            vrams.append(vr)
        if tp is not None:
            temps.append(tp)

    cpu_loads: list[float] = []
    ram_frees: list[float] = []
    for line in (cpu_csv or '').splitlines():
        parts = [x.strip() for x in line.split(',')]
        if len(parts) < 3:
            continue
        c = _parse_float(parts[1])
        rf = _parse_float(parts[2])
        if c is not None:
            cpu_loads.append(c)
        if rf is not None:
            ram_frees.append(rf)

    out: dict = {'samples_gpu': len(gpu_utils), 'samples_cpu': len(cpu_loads)}
    if duration_s is not None:
        out['duration_s'] = round(max(0.0, duration_s), 1)
    if gpu_utils:
        busy_cnt = sum(1 for u in gpu_utils if u >= 10.0)
        out['gpu_busy_pct'] = round(busy_cnt / len(gpu_utils) * 100.0, 1)
        out['gpu_util_avg_pct'] = round(sum(gpu_utils) / len(gpu_utils), 1)
        out['gpu_util_peak_pct'] = round(max(gpu_utils), 1)
    if powers:
        p_avg = sum(powers) / len(powers)
        out['gpu_power_avg_w'] = round(p_avg, 1)
        out['gpu_power_peak_w'] = round(max(powers), 1)
        if GPU_POWER_LIMIT_W > 0:
            out['gpu_power_pct'] = round(p_avg / GPU_POWER_LIMIT_W * 100.0, 1)
    if vrams:
        out['vram_avg_mib'] = round(sum(vrams) / len(vrams), 0)
        out['vram_peak_mib'] = round(max(vrams), 0)
    if temps:
        out['gpu_temp_peak_c'] = round(max(temps), 1)
    if cpu_loads:
        out['cpu_avg_pct'] = round(sum(cpu_loads) / len(cpu_loads), 1)
        out['cpu_peak_pct'] = round(max(cpu_loads), 1)
    if ram_frees:
        out['ram_free_min_gb'] = round(min(ram_frees) / 1024.0, 2)
    if progress_count is not None and duration_s and duration_s > 0:
        out['progress_count'] = progress_count
        out['items_per_min'] = round(progress_count / (duration_s / 60.0), 2)

    if group == 'gpu' and len(gpu_utils) >= 5:
        busy, util = out['gpu_busy_pct'], out['gpu_util_avg_pct']
        power = out.get('gpu_power_pct')
        # Low power alone is not a problem: ray tracing keeps a GPU fully busy well below its board limit.
        out['underutilized'] = busy < 70.0 or (util < 80.0 and power is not None and power < 60.0)
        if out['underutilized']:
            out['diagnosis'] = (f'GPU busy {busy}% of the time, average load {util}%'
                                + (f', power {power}% of the limit' if power is not None else '')
                                + '; look for a CPU-bound stage, uncached simulation data or too few workers')
    return out


def _validate_job_id(job_id: str) -> str:
    if not JOB_ID_RE.match(job_id):
        raise ValueError(f'Invalid job_id: {job_id}')
    return job_id


def _build_job_launch_ps(spec: dict) -> tuple[str, str]:
    """Return (job_id, ps_snippet) to create and launch one detached job."""
    job_id = spec['id']
    target = spec['target']
    command = spec['command']
    workdir = spec.get('workdir') or ''
    group = spec.get('group') or 'unlimited'
    after = spec.get('after') or []
    after_mode = spec.get('after_mode') or 'ok'
    priority = spec.get('priority') or ('BelowNormal' if group in ('gpu', 'cpu') else 'Normal')
    telemetry = bool(spec.get('telemetry', True))
    label = spec.get('label') or ''
    dag_id = spec.get('dag_id') or ''
    step_name = spec.get('step_name') or ''
    progress_glob = spec.get('progress_glob') or ''
    progress_total = int(spec.get('progress_total') or 0)

    win_job_dir = f'{WIN_JOBS_DIR}\\{job_id}'
    wsl_job_dir = f'{WSL_JOBS_DIR}/{job_id}'

    if target == 'wsl':
        inner = 'set -uo pipefail\n'
        if workdir:
            inner += f'mkdir -p {json.dumps(workdir)} && cd {json.dumps(workdir)}\n'
        inner += command + '\n'
        script_b64 = base64.b64encode(inner.encode('utf-8')).decode()
        script_name = 'run.sh'
        exec_block = (
            "& wsl.exe -- bash -lc \"bash '$wslDir/run.sh'\" *>&1 | Out-File -FilePath $log -Encoding utf8 -Append\n"
        )
    else:
        win_body = (f"Set-Location -LiteralPath {psquote(workdir)}\n" if workdir else '') + command + '\n'
        script_b64 = base64.b64encode(win_body.encode('utf-8')).decode()
        script_name = 'run.ps1'
        exec_block = (
            "& powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File (Join-Path $dir 'run.ps1') *>&1 | Out-File -FilePath $log -Encoding utf8 -Append\n"
        )

    after_ps = '@(' + ','.join(psquote(a) for a in after) + ')'
    default_limits_ps = '@{' + ';'.join(f"{psquote(k)}={int(v)}" for k, v in DEFAULT_GROUP_LIMITS.items()) + '}'
    priority_ps = (
        "try { (Get-Process -Id $PID).PriorityClass = 'BelowNormal' } catch {}\n"
        if priority == 'BelowNormal' else ''
    )

    runner_ps = f"""
$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$dir = {psquote(win_job_dir)}
$wslDir = {psquote(wsl_job_dir)}
$jobsDir = {psquote(WIN_JOBS_DIR)}
$groupsFile = {psquote(WIN_GROUPS_FILE)}
$shutdownMarker = {psquote(WIN_SHUTDOWN_MARKER)}
$jobId = {psquote(job_id)}
$group = {psquote(group)}
$after = {after_ps}
$afterMode = {psquote(after_mode)}
$enableTel = {'$true' if telemetry else '$false'}
$log = Join-Path $dir 'output.log'
$ecPath = Join-Path $dir 'exit_code.txt'
$statePath = Join-Path $dir 'state.txt'
$startedPath = Join-Path $dir 'started_at.txt'
$finishedPath = Join-Path $dir 'finished_at.txt'
$samplersPath = Join-Path $dir 'samplers.json'
$utf8 = [Text.UTF8Encoding]::new($false)
{priority_ps}
{JOB_PROCESS_PS}
function Write-State([string]$s) {{ [IO.File]::WriteAllText($statePath, $s, $utf8) }}
function Finish-Job([int]$code, [string]$finalState) {{
  [IO.File]::WriteAllText($ecPath, "$code", [Text.Encoding]::ASCII)
  [IO.File]::WriteAllText($finishedPath, (Get-Date -Format o), $utf8)
  Write-State $finalState
}}

Write-State 'queued'

# 1. Wait for upstream DAG dependencies
if ($after.Count -gt 0) {{
  foreach ($dep in $after) {{
    $depDir = Join-Path $jobsDir $dep
    $depEc = Join-Path $depDir 'exit_code.txt'
    $depMetaPath = Join-Path $depDir 'meta.json'
    while ($true) {{
      if (Test-Path -LiteralPath $depEc) {{
        $depCode = [int](Get-Content -Raw -LiteralPath $depEc).Trim()
        if ($afterMode -eq 'ok' -and $depCode -ne 0) {{
          [IO.File]::AppendAllText($log, "[PocketFleet] Dependency $dep failed with exit code $depCode; skipping $jobId.`n", $utf8)
          Finish-Job 125 'dependency_failed'
          exit 125
        }}
        break
      }}
      if (Test-Path -LiteralPath $depMetaPath) {{
        try {{ $dm = Get-Content -Raw -Encoding UTF8 -LiteralPath $depMetaPath | ConvertFrom-Json }} catch {{ Start-Sleep -Milliseconds 500; continue }}
        if ($dm.pid -gt 0 -and !(Get-JobProcess $dm)) {{
          if (!(Test-Path -LiteralPath $depEc)) {{
            if ($afterMode -eq 'ok') {{
              [IO.File]::AppendAllText($log, "[PocketFleet] Dependency $dep exited unexpectedly; skipping $jobId.`n", $utf8)
              Finish-Job 125 'dependency_failed'
              exit 125
            }}
            break
          }}
        }}
      }} else {{
        Start-Sleep -Seconds 2
        if (!(Test-Path -LiteralPath $depMetaPath)) {{
          if ($afterMode -eq 'ok') {{
            [IO.File]::AppendAllText($log, "[PocketFleet] Dependency $dep missing; skipping $jobId.`n", $utf8)
            Finish-Job 125 'dependency_failed'
            exit 125
          }}
          break
        }}
        continue
      }}
      Start-Sleep -Seconds 2
    }}
  }}
}}

# 2. Group concurrency slot admission (FIFO via Named Mutex)
if ($group -and $group -ne 'unlimited' -and $group -ne 'none') {{
  $defaults = {default_limits_ps}
  $mtx = New-Object System.Threading.Mutex($false, 'Local\\PocketFleetQueueLock')
  while ($true) {{
    $acquired = $false
    try {{
      try {{ $acquired = $mtx.WaitOne(15000) }} catch [System.Threading.AbandonedMutexException] {{ $acquired = $true }}
      if ($acquired) {{
        $limit = if ($defaults.ContainsKey($group)) {{ [int]$defaults[$group] }} else {{ 1 }}
        if (Test-Path -LiteralPath $groupsFile) {{
          try {{
            $cfg = Get-Content -Raw -Encoding UTF8 -LiteralPath $groupsFile | ConvertFrom-Json
            if ($cfg.PSObject.Properties[$group]) {{ $limit = [int]$cfg.$group }}
          }} catch {{}}
        }}
        if ($limit -lt 1) {{ $limit = 1 }}
        $activeRunning = 0
        $earlierQueued = 0
        foreach ($d in Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue) {{
          if ($d.Name -eq $jobId) {{ continue }}
          if (Test-Path -LiteralPath (Join-Path $d.FullName 'exit_code.txt')) {{ continue }}
          $mp = Join-Path $d.FullName 'meta.json'
          if (!(Test-Path -LiteralPath $mp)) {{ continue }}
          try {{ $m = Get-Content -Raw -Encoding UTF8 -LiteralPath $mp | ConvertFrom-Json }} catch {{ continue }}
          $mg = if ($m.PSObject.Properties['group'] -and $m.group) {{ $m.group }} else {{ 'unlimited' }}
          if ($mg -ne $group) {{ continue }}
          if ($m.pid -gt 0 -and !(Get-JobProcess $m)) {{ continue }}
          $sp = Join-Path $d.FullName 'state.txt'
          $st = if (Test-Path -LiteralPath $sp) {{ (Get-Content -Raw -LiteralPath $sp).Trim() }} else {{ 'running' }}
          if ($st -eq 'running') {{ $activeRunning++ }}
          elseif ($st -eq 'queued' -and [string]::CompareOrdinal($d.Name, $jobId) -lt 0) {{ $earlierQueued++ }}
        }}
        if (($activeRunning + $earlierQueued) -lt $limit) {{
          Write-State 'running'
          [IO.File]::WriteAllText($startedPath, (Get-Date -Format o), $utf8)
          break
        }}
      }}
    }} finally {{
      if ($acquired) {{ try {{ $mtx.ReleaseMutex() }} catch {{}} }}
    }}
    Start-Sleep -Seconds 2
  }}
  $mtx.Dispose()
}} else {{
  Write-State 'running'
  [IO.File]::WriteAllText($startedPath, (Get-Date -Format o), $utf8)
}}

# 3. Start lightweight telemetry samplers
$nvProc = $null
$cpuProc = $null
if ($enableTel) {{
  try {{
    $gpuCsv = Join-Path $dir 'gpu.csv'
    $nvProc = Start-Process -FilePath 'nvidia-smi.exe' -ArgumentList '--query-gpu=timestamp,utilization.gpu,utilization.memory,power.draw,memory.used,temperature.gpu','--format=csv,noheader,nounits','-l','1' -PassThru -NoNewWindow -RedirectStandardOutput $gpuCsv -RedirectStandardError (Join-Path $dir 'gpu.err')
  }} catch {{}}
  try {{
    $cpuCsv = Join-Path $dir 'cpu.csv'
    $cpuScript = Join-Path $dir 'cpu_sampler.ps1'
    $cpuProc = Start-Process -FilePath 'powershell.exe' -ArgumentList '-NoLogo','-NoProfile','-NonInteractive','-WindowStyle','Hidden','-ExecutionPolicy','Bypass','-File',$cpuScript,'-ParentPid',"$PID",'-OutCsv',$cpuCsv -PassThru -NoNewWindow
  }} catch {{}}
  $sPids = [ordered]@{{ nv_pid = if($nvProc){{$nvProc.Id}}else{{$null}}; cpu_pid = if($cpuProc){{$cpuProc.Id}}else{{$null}} }}
  [IO.File]::WriteAllText($samplersPath, ($sPids | ConvertTo-Json -Compress), $utf8)
}}

# 4. Run workload and clean up deterministically
$code = 1
try {{
  {exec_block}
  $code = if ($null -eq $LASTEXITCODE) {{ 0 }} else {{ [int]$LASTEXITCODE }}
}} finally {{
  if ($nvProc) {{ try {{ Stop-Process -Id $nvProc.Id -Force -ErrorAction SilentlyContinue }} catch {{}} }}
  if ($cpuProc) {{ try {{ Stop-Process -Id $cpuProc.Id -Force -ErrorAction SilentlyContinue }} catch {{}} }}
  Finish-Job $code 'finished'
  # 5. Optional idle-shutdown trigger if requested on lease release
  if (Test-Path -LiteralPath $shutdownMarker) {{
    try {{
      $otherBusy = $false
      foreach ($d in Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue) {{
        if ($d.Name -eq $jobId) {{ continue }}
        if (Test-Path -LiteralPath (Join-Path $d.FullName 'exit_code.txt')) {{ continue }}
        $mp = Join-Path $d.FullName 'meta.json'
        if (Test-Path -LiteralPath $mp) {{
          $m = Get-Content -Raw -Encoding UTF8 -LiteralPath $mp | ConvertFrom-Json
          if (Get-JobProcess $m) {{ $otherBusy = $true; break }}
        }}
      }}
      $protected = {protected_ps()}
      if (!$otherBusy -and @($protected).Count -eq 0) {{
        $mk = Get-Content -Raw -Encoding UTF8 -LiteralPath $shutdownMarker | ConvertFrom-Json
        $grace = if ($mk.grace_seconds) {{ [int]$mk.grace_seconds }} else {{ 180 }}
        Remove-Item -LiteralPath $shutdownMarker -Force -ErrorAction SilentlyContinue
        & shutdown.exe /s /t $grace /c 'PocketFleet: all queued jobs finished' 2>$null | Out-Null
      }}
    }} catch {{}}
  }}
}}
""".strip()

    runner_b64 = base64.b64encode(runner_ps.encode('utf-8')).decode()
    cpu_sampler_b64 = base64.b64encode(CPU_SAMPLER_PS.encode('utf-8')).decode()
    after_meta_ps = '@(' + ','.join(psquote(a) for a in after) + ')'

    snippet = f"""
$dir = {psquote(win_job_dir)}
New-Item -ItemType Directory -Force -Path $dir | Out-Null
[IO.File]::WriteAllBytes((Join-Path $dir {psquote(script_name)}), [Convert]::FromBase64String('{script_b64}'))
[IO.File]::WriteAllBytes((Join-Path $dir 'runner.ps1'), [Convert]::FromBase64String('{runner_b64}'))
[IO.File]::WriteAllBytes((Join-Path $dir 'cpu_sampler.ps1'), [Convert]::FromBase64String('{cpu_sampler_b64}'))
[IO.File]::WriteAllText((Join-Path $dir 'state.txt'), 'queued', [Text.UTF8Encoding]::new($false))
$nowIso = (Get-Date -Format o)
$meta = [ordered]@{{
  id = {psquote(job_id)}
  pid = 0
  target = {psquote(target)}
  group = {psquote(group)}
  label = {psquote(label)}
  dag_id = {psquote(dag_id)}
  step_name = {psquote(step_name)}
  after = {after_meta_ps}
  after_mode = {psquote(after_mode)}
  priority = {psquote(priority)}
  telemetry = {'$true' if telemetry else '$false'}
  progress_glob = {psquote(progress_glob)}
  progress_total = {progress_total}
  workdir = {psquote(workdir)}
  submitted_at = $nowIso
  started_at = $nowIso
}}
[IO.File]::WriteAllText((Join-Path $dir 'meta.json'), ($meta | ConvertTo-Json -Depth 4 -Compress), [Text.UTF8Encoding]::new($false))
$runnerPath = Join-Path $dir 'runner.ps1'
$cmdLine = 'powershell.exe -NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "' + $runnerPath + '"'
$created = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{ CommandLine = $cmdLine }}
if ($created.ReturnValue -ne 0) {{ throw ('Win32_Process.Create failed: ' + $created.ReturnValue) }}
$meta.pid = $created.ProcessId
[IO.File]::WriteAllText((Join-Path $dir 'meta.json'), ($meta | ConvertTo-Json -Depth 4 -Compress), [Text.UTF8Encoding]::new($false))
$results += $meta
"""
    return job_id, snippet


def launch_bg_jobs(specs: list[dict]) -> list[dict]:
    """Launch one or more detached jobs on the worker in a single SSH call."""
    if any(spec['target'] == 'wsl' for spec in specs):
        require_wsl()
    remote_ps('$PID')  # repairs a stale connection first, because the launch itself must not be repeated
    parts = ['$results = @()']
    for spec in specs:
        _, snip = _build_job_launch_ps(spec)
        parts.append(snip)
    parts.append('ConvertTo-Json -InputObject @($results) -Depth 5 -Compress')
    raw = remote_ps('\n'.join(parts), timeout=45, retry=False)
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else [parsed]


def cmd_run(args) -> dict:
    if not args.bg:
        if args.target == 'wsl':
            res = remote_wsl(args.command, workdir=args.workdir, timeout=args.timeout)
            return {'target': 'wsl', 'mode': 'sync', **res}
        ps = ''
        if args.workdir:
            ps += f"Set-Location -LiteralPath {psquote(args.workdir)};"
        ps += args.command
        out = remote_ps(ps, timeout=args.timeout)
        return {'target': 'win', 'mode': 'sync', 'exit_code': 0, 'output': out}

    job_id = f"job-{now_dt().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    spec = {
        'id': job_id,
        'target': args.target,
        'command': args.command,
        'workdir': args.workdir or '',
        'group': getattr(args, 'group', None) or 'unlimited',
        'after': [],
        'priority': getattr(args, 'priority', None) or 'Normal',
        'telemetry': not getattr(args, 'no_telemetry', False),
        'label': getattr(args, 'label', '') or '',
    }
    meta = launch_bg_jobs([spec])[0]
    return {'target': args.target, 'mode': 'background', 'job': meta}


def cmd_submit(args) -> dict:
    after_ids = []
    for raw_item in (args.after or []):
        for tok in raw_item.split(','):
            tok = tok.strip()
            if tok:
                after_ids.append(_validate_job_id(tok))
    group = args.group or ('wsl' if args.target == 'wsl' else 'default')
    job_id = f"job-{now_dt().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"
    spec = {
        'id': job_id,
        'target': args.target,
        'command': args.command,
        'workdir': args.workdir or '',
        'group': group,
        'after': after_ids,
        'after_mode': args.after_mode,
        'priority': args.priority or ('BelowNormal' if group in ('gpu', 'cpu') else 'Normal'),
        'telemetry': not args.no_telemetry,
        'label': args.label or '',
        'progress_glob': args.progress_glob or '',
        'progress_total': args.progress_total or 0,
    }
    meta = launch_bg_jobs([spec])[0]
    return {
        'submitted': True,
        'job': meta,
        'wait_cmd': f'pcctl wait {job_id}',
    }


def cmd_dag(args) -> dict:
    if args.dag_cmd == 'status':
        ps = f"""
$jobsDir = {psquote(WIN_JOBS_DIR)}
$dagId = {psquote(args.dag_id)}
$items = @()
if (Test-Path -LiteralPath $jobsDir) {{
  foreach ($d in Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue | Sort-Object Name) {{
    $mp = Join-Path $d.FullName 'meta.json'
    if (!(Test-Path -LiteralPath $mp)) {{ continue }}
    $m = Get-Content -Raw -Encoding UTF8 -LiteralPath $mp | ConvertFrom-Json
    if (-not ($m.PSObject.Properties['dag_id'] -and $m.dag_id -eq $dagId)) {{ continue }}
    $ecPath = Join-Path $d.FullName 'exit_code.txt'
    $stPath = Join-Path $d.FullName 'state.txt'
    $exitCode = if (Test-Path -LiteralPath $ecPath) {{ [int](Get-Content -Raw -LiteralPath $ecPath).Trim() }} else {{ $null }}
    $alive = [bool](Get-JobProcess $m)
    $stRaw = if (Test-Path -LiteralPath $stPath) {{ (Get-Content -Raw -LiteralPath $stPath).Trim() }} else {{ '' }}
    $state = if ($null -ne $exitCode) {{ if ($stRaw -eq 'dependency_failed') {{ 'dependency_failed' }} elseif ($stRaw -eq 'cancelled') {{ 'cancelled' }} else {{ 'finished' }} }} elseif ($alive) {{ if ($stRaw -eq 'queued') {{ 'queued' }} else {{ 'running' }} }} else {{ 'exited_unknown' }}
    $items += [ordered]@{{ id=$m.id; step_name=$m.step_name; group=$m.group; target=$m.target; after=$m.after; state=$state; exit_code=$exitCode; alive=$alive }}
  }}
}}
[ordered]@{{ dag_id=$dagId; jobs=$items; count=$items.Count }} | ConvertTo-Json -Depth 5 -Compress
"""
        return json.loads(remote_ps(ps, timeout=30))

    # dag submit
    if args.file == '-':
        raw = sys.stdin.read()
    else:
        raw = Path(args.file).expanduser().read_text(encoding='utf-8')
    doc = json.loads(raw)
    steps = doc.get('steps') or []
    if not steps:
        raise ValueError('DAG file must contain a non-empty "steps" array')
    defaults = doc.get('defaults') or {}
    dag_name = doc.get('name') or 'dag'
    dag_id = f"dag-{now_dt().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"

    by_name: dict[str, dict] = {}
    for s in steps:
        name = s.get('name')
        if not name or not isinstance(name, str):
            raise ValueError('Every DAG step must have a string "name"')
        if name in by_name:
            raise ValueError(f'Duplicate DAG step name: {name}')
        if not s.get('command'):
            raise ValueError(f'DAG step "{name}" missing "command"')
        by_name[name] = s

    # Topological sort (Kahn's algorithm) to detect cycles and submit in dependency order
    in_deg = {name: 0 for name in by_name}
    children: dict[str, list[str]] = {name: [] for name in by_name}
    for name, s in by_name.items():
        for dep in (s.get('after') or []):
            if dep in by_name:
                in_deg[name] += 1
                children[dep].append(name)
            elif not JOB_ID_RE.match(dep):
                raise ValueError(f'Step "{name}" references unknown dependency "{dep}"')
    order: list[str] = []
    ready = [n for n, d in in_deg.items() if d == 0]
    while ready:
        cur = ready.pop(0)
        order.append(cur)
        for ch in children[cur]:
            in_deg[ch] -= 1
            if in_deg[ch] == 0:
                ready.append(ch)
    if len(order) != len(by_name):
        raise ValueError('Cycle detected in DAG dependencies')

    ts_prefix = now_dt().strftime('%Y%m%d-%H%M%S')
    name_to_id: dict[str, str] = {}
    specs: list[dict] = []
    for idx, name in enumerate(order):
        s = by_name[name]
        # Zero-padded index preserves FIFO order within the same timestamp second
        jid = f"job-{ts_prefix}-{idx:02d}-{secrets.token_hex(2)}"
        name_to_id[name] = jid
        target = s.get('target') or defaults.get('target') or 'win'
        group = s.get('group') or defaults.get('group') or ('wsl' if target == 'wsl' else 'default')
        resolved_after = [name_to_id[d] if d in name_to_id else d for d in (s.get('after') or [])]
        specs.append({
            'id': jid,
            'target': target,
            'command': s['command'],
            'workdir': s.get('workdir', defaults.get('workdir', '')),
            'group': group,
            'after': resolved_after,
            'after_mode': s.get('after_mode', defaults.get('after_mode', 'ok')),
            'priority': s.get('priority', defaults.get('priority')) or ('BelowNormal' if group in ('gpu', 'cpu') else 'Normal'),
            'telemetry': s.get('telemetry', defaults.get('telemetry', True)),
            'label': s.get('label') or f'{dag_name}:{name}',
            'dag_id': dag_id,
            'step_name': name,
            'progress_glob': s.get('progress_glob', ''),
            'progress_total': s.get('progress_total', 0),
        })

    metas = launch_bg_jobs(specs)
    return {
        'submitted': True,
        'dag_id': dag_id,
        'name': dag_name,
        'step_to_job': name_to_id,
        'jobs': metas,
        'wait_cmd': f'pcctl wait --dag {dag_id}',
    }


def _fetch_job_details(job_ids: list[str], tail_lines: int = 80, include_telemetry: bool = True) -> list[dict]:
    ids_ps = '@(' + ','.join(psquote(j) for j in job_ids) + ')'
    inc_tel = '$true' if include_telemetry else '$false'
    ps = f"""
$jobsDir = {psquote(WIN_JOBS_DIR)}
$ids = {ids_ps}
$out = @()
foreach ($jid in $ids) {{
  $dir = Join-Path $jobsDir $jid
  if (!(Test-Path -LiteralPath $dir)) {{
    $out += [ordered]@{{ id=$jid; missing=$true }}
    continue
  }}
  $meta = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $dir 'meta.json') | ConvertFrom-Json
  $ecPath = Join-Path $dir 'exit_code.txt'
  $stPath = Join-Path $dir 'state.txt'
  $startPath = Join-Path $dir 'started_at.txt'
  $finPath = Join-Path $dir 'finished_at.txt'
  $logPath = Join-Path $dir 'output.log'
  $exitCode = if (Test-Path -LiteralPath $ecPath) {{ [int](Get-Content -Raw -LiteralPath $ecPath).Trim() }} else {{ $null }}
  $alive = [bool](Get-JobProcess $meta)
  $stRaw = if (Test-Path -LiteralPath $stPath) {{ (Get-Content -Raw -LiteralPath $stPath).Trim() }} else {{ '' }}
  $state = if ($null -ne $exitCode) {{
    if ($stRaw -eq 'dependency_failed') {{ 'dependency_failed' }}
    elseif ($stRaw -eq 'cancelled') {{ 'cancelled' }}
    else {{ 'finished' }}
  }} elseif ($alive) {{
    if ($stRaw -eq 'queued') {{ 'queued' }} else {{ 'running' }}
  }} else {{ 'exited_unknown' }}
  $startedRun = if (Test-Path -LiteralPath $startPath) {{ (Get-Content -Raw -LiteralPath $startPath).Trim() }} elseif ($state -eq 'queued' -or $state -eq 'dependency_failed') {{ $null }} else {{ $meta.started_at }}
  $finishedAt = if (Test-Path -LiteralPath $finPath) {{ (Get-Content -Raw -LiteralPath $finPath).Trim() }} elseif (Test-Path -LiteralPath $ecPath) {{ (Get-Item -LiteralPath $ecPath).LastWriteTime.ToString('o') }} else {{ $null }}
  $tail = ''
  if (Test-Path -LiteralPath $logPath) {{
    $tail = (Get-Content -Encoding UTF8 -Tail {int(tail_lines)} -LiteralPath $logPath -ErrorAction SilentlyContinue) -join "`n"
  }}
  $progCount = $null
  if ($meta.PSObject.Properties['progress_glob'] -and $meta.progress_glob) {{
    $progCount = @(Get-ChildItem -Path $meta.progress_glob -File -ErrorAction SilentlyContinue | Where-Object {{ $_.Length -gt 0 }}).Count
  }}
  $gpuCsv = ''
  $cpuCsv = ''
  if ({inc_tel}) {{
    $gp = Join-Path $dir 'gpu.csv'
    $cp = Join-Path $dir 'cpu.csv'
    foreach ($pair in @(@($gp, 'gpu'), @($cp, 'cpu'))) {{
      $fp = $pair[0]
      if (Test-Path -LiteralPath $fp) {{
        try {{
          $fs = [IO.FileStream]::new($fp, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::ReadWrite)
          try {{
            $sr = [IO.StreamReader]::new($fs, [Text.Encoding]::UTF8)
            $txt = $sr.ReadToEnd()
            $sr.Close()
          }} finally {{ $fs.Close() }}
          if ($pair[1] -eq 'gpu') {{ $gpuCsv = $txt }} else {{ $cpuCsv = $txt }}
        }} catch {{}}
      }}
    }}
  }}
  $out += [ordered]@{{
    id = $jid
    missing = $false
    job = $meta
    state = $state
    exit_code = $exitCode
    alive = $alive
    run_started_at = $startedRun
    finished_at = $finishedAt
    progress_count = $progCount
    log_tail = $tail
    gpu_csv = $gpuCsv
    cpu_csv = $cpuCsv
  }}
}}
ConvertTo-Json -InputObject @($out) -Depth 6 -Compress
"""
    raw = remote_ps(ps, timeout=45)
    parsed = json.loads(raw)
    items = parsed if isinstance(parsed, list) else [parsed]
    now_local = now_dt()
    for it in items:
        if it.get('missing'):
            continue
        dur_s = None
        try:
            t0 = dt.datetime.fromisoformat(it['run_started_at']) if it.get('run_started_at') else None
            t1 = dt.datetime.fromisoformat(it['finished_at']) if it.get('finished_at') else now_local
            if t0:
                if t0.tzinfo is None:
                    t0 = t0.replace(tzinfo=now_local.tzinfo)
                if t1.tzinfo is None:
                    t1 = t1.replace(tzinfo=now_local.tzinfo)
                dur_s = max(0.0, (t1 - t0).total_seconds())
        except Exception:
            pass
        if include_telemetry:
            grp = (it.get('job') or {}).get('group')
            prog_for_rate = it.get('progress_count') if it.get('state') not in ('queued', 'dependency_failed') else None
            it['telemetry'] = summarize_telemetry(
                it.pop('gpu_csv', ''),
                it.pop('cpu_csv', ''),
                duration_s=dur_s,
                group=grp,
                progress_count=prog_for_rate,
            )
        else:
            it.pop('gpu_csv', None)
            it.pop('cpu_csv', None)
    return items


def cmd_job(args) -> dict:
    jid = _validate_job_id(args.job_id)
    item = _fetch_job_details([jid], tail_lines=args.tail, include_telemetry=True)[0]
    if item.get('missing'):
        raise RuntimeError(f'Job not found: {jid}')
    return {
        'job': item['job'],
        'state': item['state'],
        'exit_code': item['exit_code'],
        'alive': item['alive'],
        'run_started_at': item.get('run_started_at'),
        'finished_at': item.get('finished_at'),
        'progress_count': item.get('progress_count'),
        'telemetry': item.get('telemetry'),
        'log_tail': item.get('log_tail', ''),
    }


def cmd_jobs(args) -> dict:
    ps = f"""
$jobsDir = {psquote(WIN_JOBS_DIR)}
$items = @()
if (Test-Path -LiteralPath $jobsDir) {{
  foreach ($d in Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First {int(args.limit)}) {{
    $metaPath = Join-Path $d.FullName 'meta.json'
    if (!(Test-Path -LiteralPath $metaPath)) {{ continue }}
    $m = Get-Content -Raw -Encoding UTF8 -LiteralPath $metaPath | ConvertFrom-Json
    $ecPath = Join-Path $d.FullName 'exit_code.txt'
    $stPath = Join-Path $d.FullName 'state.txt'
    $exitCode = if (Test-Path -LiteralPath $ecPath) {{ [int](Get-Content -Raw -LiteralPath $ecPath).Trim() }} else {{ $null }}
    $alive = [bool](Get-JobProcess $m)
    $stRaw = if (Test-Path -LiteralPath $stPath) {{ (Get-Content -Raw -LiteralPath $stPath).Trim() }} else {{ '' }}
    $state = if ($null -ne $exitCode) {{
      if ($stRaw -eq 'dependency_failed') {{ 'dependency_failed' }}
      elseif ($stRaw -eq 'cancelled') {{ 'cancelled' }}
      else {{ 'finished' }}
    }} elseif ($alive) {{
      if ($stRaw -eq 'queued') {{ 'queued' }} else {{ 'running' }}
    }} else {{ 'exited_unknown' }}
    $grp = if ($m.PSObject.Properties['group'] -and $m.group) {{ $m.group }} else {{ 'unlimited' }}
    $lbl = if ($m.PSObject.Properties['label']) {{ $m.label }} else {{ '' }}
    $dag = if ($m.PSObject.Properties['dag_id']) {{ $m.dag_id }} else {{ '' }}
    $items += [ordered]@{{ id=$m.id; pid=$m.pid; target=$m.target; group=$grp; label=$lbl; dag_id=$dag; workdir=$m.workdir; started_at=$m.started_at; state=$state; exit_code=$exitCode }}
  }}
}}
[ordered]@{{ jobs = $items; count = $items.Count }} | ConvertTo-Json -Depth 5 -Compress
"""
    return json.loads(remote_ps(ps, timeout=30))


def cmd_cancel(args) -> dict:
    jid = _validate_job_id(args.job_id)
    win_job_dir = f'{WIN_JOBS_DIR}\\{jid}'
    ps = f"""
$dir = {psquote(win_job_dir)}
if (!(Test-Path -LiteralPath $dir)) {{ throw 'Job not found' }}
$meta = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $dir 'meta.json') | ConvertFrom-Json
$killed = $false
$p = Get-JobProcess $meta
if ($p) {{
  & taskkill.exe /PID $meta.pid /T /F 2>&1 | Out-Null
  $killed = $true
}}
$spPath = Join-Path $dir 'samplers.json'
if ($killed -and (Test-Path -LiteralPath $spPath)) {{
  try {{
    $sp = Get-Content -Raw -Encoding UTF8 -LiteralPath $spPath | ConvertFrom-Json
    foreach ($pair in @(@($sp.nv_pid,'nvidia-smi'), @($sp.cpu_pid,'powershell'))) {{
      if ($pair[0]) {{ Get-Process -Id $pair[0] -ErrorAction SilentlyContinue | Where-Object {{ $_.ProcessName -eq $pair[1] }} | Stop-Process -Force -ErrorAction SilentlyContinue }}
    }}
  }} catch {{}}
}}
$ecPath = Join-Path $dir 'exit_code.txt'
if (!(Test-Path -LiteralPath $ecPath)) {{ Set-Content -LiteralPath $ecPath -Value '-15' -Encoding ascii }}
[IO.File]::WriteAllText((Join-Path $dir 'state.txt'), 'cancelled', [Text.UTF8Encoding]::new($false))
[ordered]@{{ job_id=$meta.id; pid=$meta.pid; killed=$killed; at=(Get-Date -Format o) }} | ConvertTo-Json -Compress
"""
    return json.loads(remote_ps(ps, timeout=30))


def cmd_groups(args) -> dict:
    updates = {}
    for item in (args.set or []):
        if '=' not in item:
            raise ValueError(f'Invalid --set value "{item}"; expected group=N')
        k, v = item.split('=', 1)
        k = k.strip()
        n = int(v.strip())
        if not k or n < 1:
            raise ValueError(f'Invalid group limit "{item}" (must be >= 1)')
        updates[k] = n

    upd_ps = '@{' + ';'.join(f'{psquote(k)}={v}' for k, v in updates.items()) + '}'
    defaults_ps = '@{' + ';'.join(f'{psquote(k)}={v}' for k, v in DEFAULT_GROUP_LIMITS.items()) + '}'
    ps = f"""
$nodeDir = {psquote(WIN_NODE_DIR)}
$jobsDir = {psquote(WIN_JOBS_DIR)}
$groupsFile = {psquote(WIN_GROUPS_FILE)}
New-Item -ItemType Directory -Force -Path $nodeDir | Out-Null
$limits = {defaults_ps}
if (Test-Path -LiteralPath $groupsFile) {{
  try {{
    $existing = Get-Content -Raw -Encoding UTF8 -LiteralPath $groupsFile | ConvertFrom-Json
    foreach ($p in $existing.PSObject.Properties) {{ $limits[$p.Name] = [int]$p.Value }}
  }} catch {{}}
}}
$updates = {upd_ps}
if ($updates.Count -gt 0) {{
  foreach ($k in $updates.Keys) {{ $limits[$k] = [int]$updates[$k] }}
  [IO.File]::WriteAllText($groupsFile, ($limits | ConvertTo-Json -Compress), [Text.UTF8Encoding]::new($false))
}}
$counts = @{{}}
foreach ($k in $limits.Keys) {{ $counts[$k] = [ordered]@{{ limit=$limits[$k]; running=0; queued=0 }} }}
if (Test-Path -LiteralPath $jobsDir) {{
  foreach ($d in Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue) {{
    if (Test-Path -LiteralPath (Join-Path $d.FullName 'exit_code.txt')) {{ continue }}
    $mp = Join-Path $d.FullName 'meta.json'
    if (!(Test-Path -LiteralPath $mp)) {{ continue }}
    $m = Get-Content -Raw -Encoding UTF8 -LiteralPath $mp | ConvertFrom-Json
    if (!(Get-JobProcess $m)) {{ continue }}
    $g = if ($m.PSObject.Properties['group'] -and $m.group) {{ $m.group }} else {{ 'unlimited' }}
    if (!$counts.ContainsKey($g)) {{ $counts[$g] = [ordered]@{{ limit=0; running=0; queued=0 }} }}
    $sp = Join-Path $d.FullName 'state.txt'
    $st = if (Test-Path -LiteralPath $sp) {{ (Get-Content -Raw -LiteralPath $sp).Trim() }} else {{ 'running' }}
    if ($st -eq 'queued') {{ $counts[$g].queued++ }} else {{ $counts[$g].running++ }}
  }}
}}
[ordered]@{{ at=(Get-Date -Format o); groups=$counts }} | ConvertTo-Json -Depth 5 -Compress
"""
    return json.loads(remote_ps(ps, timeout=30))


def cmd_top(args) -> dict:
    if args.job:
        return cmd_job(argparse.Namespace(job_id=args.job, tail=args.tail))

    live_ps = f"""
{CPU_BUSY_PS}
$cpuA = Get-CpuRaw
Start-Sleep -Milliseconds 1000
$cpuLoad = Get-CpuBusy $cpuA (Get-CpuRaw)
$cs = Get-CimInstance Win32_ComputerSystem
$os = Get-CimInstance Win32_OperatingSystem
$nvRaw = ''
try {{ $nvRaw = (& nvidia-smi --query-gpu=name,utilization.gpu,utilization.memory,power.draw,power.limit,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits 2>$null | Out-String).Trim() }} catch {{}}
$jobsDir = {psquote(WIN_JOBS_DIR)}
$recentIds = @()
if (Test-Path -LiteralPath $jobsDir) {{
  $recentIds = @(Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending | Select-Object -First {int(args.limit)} | ForEach-Object {{ $_.Name }})
}}
[ordered]@{{
  computer = $env:COMPUTERNAME
  cpu_load_pct = $cpuLoad
  ram_total_gb = [math]::Round($cs.TotalPhysicalMemory / 1GB, 1)
  ram_free_gb = [math]::Round($os.FreePhysicalMemory / 1MB, 1)
  gpu_csv = $nvRaw
  recent_ids = $recentIds
}} | ConvertTo-Json -Depth 4 -Compress
"""
    live = json.loads(remote_ps(live_ps, timeout=30))
    gpu_live = {}
    parts = [x.strip() for x in (live.get('gpu_csv') or '').split(',')]
    if len(parts) >= 8:
        pw = _parse_float(parts[3])
        pl = _parse_float(parts[4]) or GPU_POWER_LIMIT_W
        gpu_live = {
            'name': parts[0],
            'util_gpu_pct': _parse_float(parts[1]),
            'util_mem_pct': _parse_float(parts[2]),
            'power_w': pw,
            'power_limit_w': pl,
            'power_pct': round(pw / pl * 100.0, 1) if pw is not None and pl else None,
            'vram_used_mib': _parse_float(parts[5]),
            'vram_total_mib': _parse_float(parts[6]),
            'temp_c': _parse_float(parts[7]),
        }
    recent_ids = live.get('recent_ids') or []
    if isinstance(recent_ids, str):
        recent_ids = [recent_ids]
    job_summaries = []
    if recent_ids:
        details = _fetch_job_details(recent_ids, tail_lines=10, include_telemetry=True)
        for it in details:
            if it.get('missing'):
                continue
            m = it['job']
            job_summaries.append({
                'id': it['id'],
                'label': m.get('label') or '',
                'group': m.get('group') or 'unlimited',
                'target': m.get('target'),
                'state': it['state'],
                'exit_code': it['exit_code'],
                'progress_count': it.get('progress_count'),
                'progress_total': m.get('progress_total') or 0,
                'telemetry': it.get('telemetry'),
            })
    groups_info = cmd_groups(argparse.Namespace(set=[]))
    return {
        'at': now_iso(),
        'system': {
            'computer': live.get('computer'),
            'cpu_load_pct': live.get('cpu_load_pct'),
            'ram_total_gb': live.get('ram_total_gb'),
            'ram_free_gb': live.get('ram_free_gb'),
            'gpu': gpu_live,
        },
        'groups': groups_info.get('groups'),
        'leases': get_active_leases().get('leases'),
        'recent_jobs': job_summaries,
    }


def cmd_wait(args) -> tuple[dict, int]:
    job_ids: list[str] = [_validate_job_id(j) for j in (args.job_ids or [])]
    if args.dag:
        dag_info = cmd_dag(argparse.Namespace(dag_cmd='status', dag_id=args.dag))
        for j in dag_info.get('jobs') or []:
            if j['id'] not in job_ids:
                job_ids.append(j['id'])
    if not job_ids:
        raise ValueError('Provide at least one job_id or --dag <dag_id>')

    fail_re = re.compile(args.fail_pattern) if (not args.no_anomaly and args.fail_pattern) else None
    deadline = time.monotonic() + args.max_wait
    low_gpu_since: dict[str, float] = {}
    run_seen_since: dict[str, float] = {}
    last_progress: dict[str, tuple[int, float]] = {}
    consecutive_ssh_err = 0

    while True:
        try:
            items = _fetch_job_details(job_ids, tail_lines=args.tail, include_telemetry=False)
            live_gpu = None
            if not args.no_anomaly and any(it.get('state') == 'running' and (it.get('job') or {}).get('group') == 'gpu' for it in items):
                nv = remote_ps(
                    '(& nvidia-smi --query-gpu=utilization.gpu,power.draw --format=csv,noheader,nounits 2>$null | Out-String).Trim()',
                    timeout=15,
                )
                pts = [x.strip() for x in nv.split(',')]
                if len(pts) >= 2:
                    live_gpu = (_parse_float(pts[0]), _parse_float(pts[1]))
            consecutive_ssh_err = 0
        except Exception as exc:
            consecutive_ssh_err += 1
            if consecutive_ssh_err >= 3 or time.monotonic() >= deadline:
                return {'at': now_iso(), 'done': False, 'reason': 'ssh_poll_error', 'error': str(exc), 'job_ids': job_ids}, 1
            time.sleep(min(args.interval, 10))
            continue

        now_mono = time.monotonic()
        terminal_states = {'finished', 'dependency_failed', 'cancelled', 'exited_unknown'}
        failed_jobs = []
        done_count = 0
        anomaly_hit = None
        anomaly_code = 0

        for it in items:
            jid = it['id']
            st = it.get('state')
            if it.get('missing') or st == 'exited_unknown':
                failed_jobs.append(it)
                done_count += 1
                continue
            if st in terminal_states:
                done_count += 1
                if it.get('exit_code') != 0:
                    failed_jobs.append(it)
                continue

            if st == 'running':
                if jid not in run_seen_since:
                    run_seen_since[jid] = now_mono
                # Anomaly 1: log error regex
                if fail_re and it.get('log_tail'):
                    m = fail_re.search(it['log_tail'])
                    if m:
                        anomaly_hit = {'type': 'log_error_pattern', 'job_id': jid, 'match': m.group(0)}
                        anomaly_code = 2
                        break
                # Anomaly 2: sustained GPU underutilization on gpu-group jobs
                grp = (it.get('job') or {}).get('group')
                if not args.no_anomaly and grp == 'gpu' and live_gpu and (now_mono - run_seen_since[jid]) >= args.warmup_secs:
                    gu, gp = live_gpu
                    if gu is not None and gp is not None and gu < args.min_gpu_util and gp < args.min_gpu_power:
                        if jid not in low_gpu_since:
                            low_gpu_since[jid] = now_mono
                        elif (now_mono - low_gpu_since[jid]) >= args.low_gpu_secs:
                            anomaly_hit = {
                                'type': 'gpu_underutilized',
                                'job_id': jid,
                                'gpu_util_pct': gu,
                                'gpu_power_w': gp,
                                'low_for_secs': round(now_mono - low_gpu_since[jid], 1),
                            }
                            anomaly_code = 3
                            break
                    else:
                        low_gpu_since.pop(jid, None)
                # Anomaly 3: progress stalled
                pc = it.get('progress_count')
                if not args.no_anomaly and pc is not None and args.stall_secs > 0:
                    prev = last_progress.get(jid)
                    if prev is None or prev[0] != pc:
                        last_progress[jid] = (pc, now_mono)
                    elif (now_mono - prev[1]) >= args.stall_secs:
                        anomaly_hit = {
                            'type': 'progress_stalled',
                            'job_id': jid,
                            'progress_count': pc,
                            'stalled_for_secs': round(now_mono - prev[1], 1),
                        }
                        anomaly_code = 4
                        break

        should_exit = False
        reason = ''
        exit_rc = 0
        if anomaly_hit:
            should_exit = True
            reason = anomaly_hit['type']
            exit_rc = anomaly_code
        elif failed_jobs and not args.no_anomaly:
            should_exit = True
            reason = 'job_failed'
            exit_rc = 1
        elif args.any and done_count > 0:
            should_exit = True
            reason = 'any_finished'
            exit_rc = 1 if failed_jobs else 0
        elif done_count == len(items):
            should_exit = True
            reason = 'all_finished'
            exit_rc = 1 if failed_jobs else 0
        elif now_mono >= deadline:
            should_exit = True
            reason = 'max_wait_reached'
            exit_rc = 124

        if should_exit:
            # Final fetch WITH full telemetry summary
            final_items = _fetch_job_details(job_ids, tail_lines=args.tail, include_telemetry=True)
            return {
                'at': now_iso(),
                'done': done_count == len(items),
                'reason': reason,
                'anomaly': anomaly_hit,
                'dag_id': args.dag,
                'jobs': [
                    {
                        'id': x['id'],
                        'label': (x.get('job') or {}).get('label', ''),
                        'step_name': (x.get('job') or {}).get('step_name', ''),
                        'group': (x.get('job') or {}).get('group', ''),
                        'state': x.get('state'),
                        'exit_code': x.get('exit_code'),
                        'progress_count': x.get('progress_count'),
                        'progress_total': (x.get('job') or {}).get('progress_total', 0),
                        'telemetry': x.get('telemetry'),
                        'log_tail': x.get('log_tail', ''),
                    }
                    for x in final_items
                ],
            }, exit_rc

        time.sleep(args.interval)


def cmd_prune_jobs(args) -> dict:
    ps = f"""
$jobsDir = {psquote(WIN_JOBS_DIR)}
$cutoff = (Get-Date).AddDays(-{int(args.days)})
$removed = @()
if (Test-Path -LiteralPath $jobsDir) {{
  foreach ($d in Get-ChildItem -LiteralPath $jobsDir -Directory -ErrorAction SilentlyContinue) {{
    $ecPath = Join-Path $d.FullName 'exit_code.txt'
    if ((Test-Path -LiteralPath $ecPath) -and ($d.LastWriteTime -lt $cutoff)) {{
      Remove-Item -LiteralPath $d.FullName -Recurse -Force -ErrorAction SilentlyContinue
      $removed += $d.Name
    }}
  }}
}}
[ordered]@{{ pruned = $removed; count = $removed.Count; older_than_days = {int(args.days)} }} | ConvertTo-Json -Compress
"""
    return json.loads(remote_ps(ps, timeout=30))


def cmd_power(args) -> dict:
    if args.action == 'on':
        info, woken_now, packet = ensure_awake(timeout_sec=300)
        cancel_pending_shutdown()
        telemetry = query_remote_telemetry()
        return {'action': 'on', 'woken_now': woken_now, 'wake_packet': packet, 'device': info, 'telemetry': telemetry}

    info = device_info()
    if not info['online']:
        return {'action': 'off', 'already_offline': True, 'device': info}
    leases = get_active_leases()
    if leases['leases'] and not args.force_leases:
        return {
            'action': 'off',
            'refused': True,
            'reason': 'active_compute_leases',
            'leases': leases['leases'],
            'hint': 'Release leases first or pass --force-leases',
        }
    telemetry = query_remote_telemetry()
    if telemetry.get('protected_processes') or telemetry.get('running_bg_jobs'):
        return {
            'action': 'off',
            'refused': True,
            'reason': 'remote_workloads_active',
            'protected_processes': telemetry.get('protected_processes'),
            'running_bg_jobs': telemetry.get('running_bg_jobs'),
        }
    confirm = immediate_shutdown_and_confirm()
    with_lease_lock(lambda d: (d.update(leases=[], auto_woken=False, pending_shutdown_at=None), True))
    return {'action': 'off', **confirm}


def cmd_doctor(_args) -> dict:
    """Check the hub's power settings and the way to the worker."""
    warnings = []
    power = {}
    if sys.platform == 'darwin':
        raw = subprocess.run(['/usr/bin/pmset', '-g', 'custom'], capture_output=True, text=True).stdout
        for line in raw.partition('AC Power:')[2].splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1].isdigit():
                power[parts[0]] = int(parts[1])
        if power.get('sleep', 1) != 0:
            warnings.append('The hub sleeps on AC power; run: sudo pmset -c sleep 0 standby 0 tcpkeepalive 1 womp 1')
    info = device_info()
    telemetry = None
    if info['online']:
        try:
            telemetry = query_remote_telemetry()
        except Exception as exc:
            warnings.append(f'{DEVICE_NAME} answers but the probe failed: {exc}')
    elif not (WIN_MAC and WIN_IPV4):
        warnings.append(f'{DEVICE_NAME} is offline and has no mac/ipv4 configured, so it cannot be woken')
    leases = get_active_leases()
    return {
        'at': now_iso(),
        'healthy': not warnings,
        'warnings': warnings,
        'hub_ac_power': {k: power.get(k) for k in ('sleep', 'standby', 'tcpkeepalive', 'womp')} if power else None,
        'worker': {'device': info, 'active_leases': leases['leases'], 'auto_woken': leases.get('auto_woken', False), 'telemetry': telemetry},
    }


def _sync_excluded(rel_posix: str, patterns: list[str]) -> bool:
    parts = rel_posix.split('/')
    for pat in patterns:
        if fnmatch.fnmatch(rel_posix, pat) or any(fnmatch.fnmatch(part, pat) for part in parts):
            return True
    return False


def _remote_manifest_win(win_dir: str) -> dict[str, tuple[int, float]]:
    ps = f"""
$root = {psquote(win_dir)}
$out = @()
if (Test-Path -LiteralPath $root) {{
  $base = (Resolve-Path -LiteralPath $root).Path.TrimEnd('\\')
  $epoch = [datetime]::new(1970,1,1,0,0,0,[System.DateTimeKind]::Utc)
  foreach ($f in Get-ChildItem -LiteralPath $base -Recurse -File -ErrorAction SilentlyContinue) {{
    $rel = $f.FullName.Substring($base.Length + 1).Replace('\\','/')
    $mt = [math]::Floor(($f.LastWriteTimeUtc - $epoch).TotalSeconds)
    $out += "$rel`t$($f.Length)`t$mt"
  }}
}}
$out -join "`n"
"""
    raw = remote_ps(ps, timeout=30)
    manifest: dict[str, tuple[int, float]] = {}
    for line in raw.splitlines():
        parts = line.split('\t')
        if len(parts) == 3:
            try:
                manifest[parts[0]] = (int(parts[1]), float(parts[2]))
            except ValueError:
                pass
    return manifest


def _remote_manifest_wsl(wsl_dir: str) -> dict[str, tuple[int, float]]:
    cmd = (
        f'if [ -d {json.dumps(wsl_dir)} ]; then '
        f'python3 -c "import os,sys; r=sys.argv[1]\n'
        'for dp,_,fns in os.walk(r):\n'
        '  for fn in fns:\n'
        '    p=os.path.join(dp,fn); st=os.stat(p)\n'
        '    print(os.path.relpath(p,r)+\'\\t\'+str(st.st_size)+\'\\t\'+str(int(st.st_mtime)))" '
        f'{json.dumps(wsl_dir)}; fi'
    )
    res = remote_wsl(cmd, timeout=30)
    manifest: dict[str, tuple[int, float]] = {}
    for line in (res.get('output') or '').splitlines():
        parts = line.split('\t')
        if len(parts) == 3:
            try:
                manifest[parts[0]] = (int(parts[1]), float(parts[2]))
            except ValueError:
                pass
    return manifest


def cmd_sync(args) -> dict:
    local = Path(args.local).expanduser().resolve()
    remote_path = args.remote
    target = args.target
    if target == 'auto':
        target = 'win' if WIN_PATH_RE.match(remote_path) else 'wsl'

    excludes: list[str] = [] if args.no_default_excludes else list(DEFAULT_SYNC_EXCLUDES)
    excludes.extend(args.exclude or [])
    compress_flag = '' if args.no_compress else 'z'
    tar_env = os.environ.copy()
    tar_env['COPYFILE_DISABLE'] = '1'
    if not args.no_compress:
        tar_env['GZIP'] = '-1'

    if args.direction == 'push':
        if not local.exists():
            raise RuntimeError(f'Local path does not exist: {local}')

        tmp_list_path: str | None = None
        transferred_files: int | None = None
        try:
            if local.is_dir():
                if args.incremental:
                    remote_mf = _remote_manifest_win(remote_path) if target == 'win' else _remote_manifest_wsl(remote_path)
                    changed: list[str] = []
                    for dp, dns, fns in os.walk(local):
                        rel_dp = os.path.relpath(dp, local)
                        dns[:] = [
                            d for d in dns
                            if not _sync_excluded((d if rel_dp == '.' else f'{rel_dp}/{d}').replace(os.sep, '/'), excludes)
                        ]
                        for fn in fns:
                            rel = (fn if rel_dp == '.' else f'{rel_dp}/{fn}').replace(os.sep, '/')
                            if _sync_excluded(rel, excludes):
                                continue
                            st = os.stat(os.path.join(dp, fn))
                            rem = remote_mf.get(rel)
                            if rem is None or rem[0] != st.st_size or st.st_mtime > rem[1] + 2.0:
                                changed.append(rel)
                    transferred_files = len(changed)
                    if not changed:
                        return {
                            'direction': 'push',
                            'target': target,
                            'incremental': True,
                            'local': str(local),
                            'remote': remote_path,
                            'transferred_files': 0,
                            'skipped_unchanged': True,
                            'ok': True,
                        }
                    tf = tempfile.NamedTemporaryFile('w', delete=False, encoding='utf-8')
                    tf.write('\n'.join(changed) + '\n')
                    tf.close()
                    tmp_list_path = tf.name
                    tar_cmd = ['/usr/bin/tar', f'-c{compress_flag}f', '-', '-C', str(local), '-T', tmp_list_path]
                else:
                    tar_cmd = ['/usr/bin/tar', f'-c{compress_flag}f', '-']
                    for pat in excludes:
                        tar_cmd.extend(['--exclude', pat])
                    tar_cmd.extend(['-C', str(local), '.'])
            else:
                tar_cmd = ['/usr/bin/tar', f'-c{compress_flag}f', '-', '-C', str(local.parent), local.name]
                transferred_files = 1

            if target == 'win':
                win_dir = remote_path.replace('/', '\\')
                remote_ps(f'New-Item -ItemType Directory -Force -Path {psquote(win_dir)} | Out-Null', timeout=20)
                ssh_cmd = ssh_base_args() + [
                    '-T',
                    WIN_SSH_HOST,
                    f'C:\\Windows\\system32\\tar.exe -x{compress_flag}f - -C "{win_dir}"',
                ]
            else:
                remote_cmd = f'mkdir -p {json.dumps(remote_path)} && tar -x{compress_flag}f - -C {json.dumps(remote_path)}'
                b64_cmd = base64.b64encode(remote_cmd.encode('utf-8')).decode()
                ssh_cmd = ssh_base_args() + [
                    '-T',
                    WIN_SSH_HOST,
                    f'wsl.exe -- python3 -c "import base64,os,sys;os.execvp(\'bash\',[\'bash\',\'-c\',base64.b64decode(sys.argv[1]).decode()])" {b64_cmd}',
                ]

            p1 = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=tar_env)
            p2 = subprocess.Popen(ssh_cmd, stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert p1.stdout is not None
            p1.stdout.close()
            _, err2 = p2.communicate(timeout=args.timeout)
            _, err1 = p1.communicate(timeout=30)
            if p1.returncode != 0 or p2.returncode != 0:
                raise RuntimeError(f'Sync push ({target}) failed: tar({p1.returncode})={err1.decode(errors="replace")} ssh({p2.returncode})={err2.decode(errors="replace")}')
            res = {'direction': 'push', 'target': target, 'incremental': bool(args.incremental), 'compressed': not args.no_compress, 'local': str(local), 'remote': remote_path, 'ok': True}
            if transferred_files is not None:
                res['transferred_files'] = transferred_files
            return res
        finally:
            if tmp_list_path:
                try:
                    os.unlink(tmp_list_path)
                except OSError:
                    pass

    # pull
    local.mkdir(parents=True, exist_ok=True)
    if target == 'win':
        win_path = remote_path.replace('/', '\\')
        kind = remote_ps(
            f"$p={psquote(win_path)}; if(!(Test-Path -LiteralPath $p)){{'missing'}} elseif(Test-Path -LiteralPath $p -PathType Container){{'dir'}} else{{'file'}}",
            timeout=20,
        ).strip()
        if kind == 'missing':
            raise RuntimeError(f'Remote Windows path does not exist: {win_path}')
        excl_str = ' '.join(f'--exclude "{pat}"' for pat in excludes)
        if kind == 'dir':
            remote_tar = f'C:\\Windows\\system32\\tar.exe -c{compress_flag}f - {excl_str} -C "{win_path}" .'
        else:
            parent_dir = win_path.rsplit('\\', 1)[0] if '\\' in win_path else '.'
            if len(parent_dir) == 2 and parent_dir[1] == ':':
                parent_dir += '\\'
            base_name = win_path.rsplit('\\', 1)[-1]
            remote_tar = f'C:\\Windows\\system32\\tar.exe -c{compress_flag}f - -C "{parent_dir}" "{base_name}"'
        ssh_cmd = ssh_base_args() + ['-T', WIN_SSH_HOST, remote_tar]
    else:
        excl_args = ' '.join(f'--exclude={json.dumps(pat)}' for pat in excludes)
        remote_cmd = (
            f'if [ -d {json.dumps(remote_path)} ]; then tar -c{compress_flag}f - {excl_args} -C {json.dumps(remote_path)} .; '
            f'else tar -c{compress_flag}f - -C "$(dirname {json.dumps(remote_path)})" "$(basename {json.dumps(remote_path)})"; fi'
        )
        b64_cmd = base64.b64encode(remote_cmd.encode('utf-8')).decode()
        ssh_cmd = ssh_base_args() + [
            '-T',
            WIN_SSH_HOST,
            f'wsl.exe -- python3 -c "import base64,os,sys;os.execvp(\'bash\',[\'bash\',\'-c\',base64.b64decode(sys.argv[1]).decode()])" {b64_cmd}',
        ]

    tar_cmd = ['/usr/bin/tar', f'-x{compress_flag}f', '-', '-C', str(local)]
    p1 = subprocess.Popen(ssh_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p2 = subprocess.Popen(tar_cmd, stdin=p1.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=tar_env)
    assert p1.stdout is not None
    p1.stdout.close()
    _, err2 = p2.communicate(timeout=args.timeout)
    _, err1 = p1.communicate(timeout=30)
    if p1.returncode != 0 or p2.returncode != 0:
        raise RuntimeError(f'Sync pull ({target}) failed: ssh({p1.returncode})={err1.decode(errors="replace")} tar({p2.returncode})={err2.decode(errors="replace")}')
    return {'direction': 'pull', 'target': target, 'compressed': not args.no_compress, 'local': str(local), 'remote': remote_path, 'ok': True}


def cmd_release(args) -> dict:
    def _remove(data):
        before = len(data['leases'])
        if args.all:
            data['leases'] = []
        else:
            data['leases'] = [x for x in data['leases'] if x['id'] != args.lease_id]
        remaining = len(data['leases'])
        auto_woken = bool(data.get('auto_woken', False))
        return {'removed': before - remaining, 'remaining': remaining, 'auto_woken': auto_woken}, True

    rel = with_lease_lock(_remove)
    result = {'released': True, **rel, 'shutdown_action': 'none'}
    if args.no_shutdown or rel['remaining'] > 0 or not rel['auto_woken']:
        if not rel['auto_woken']:
            result['shutdown_reason'] = 'not_auto_woken_preserve_user_session'
        elif rel['remaining'] > 0:
            result['shutdown_reason'] = 'other_leases_active'
        else:
            result['shutdown_reason'] = 'no_shutdown_requested'
        return result

    info = device_info()
    if not info['online']:
        with_lease_lock(lambda d: (d.update(auto_woken=False), True))
        result['shutdown_action'] = 'already_offline'
        return result

    telemetry = query_remote_telemetry()
    if telemetry.get('protected_processes') or telemetry.get('running_bg_jobs'):
        if getattr(args, 'shutdown_when_idle', False) and not telemetry.get('protected_processes'):
            mk = json.dumps({'grace_seconds': int(args.grace), 'requested_at': now_iso()})
            remote_ps(
                f"New-Item -ItemType Directory -Force -Path {psquote(WIN_NODE_DIR)} | Out-Null;"
                f"[IO.File]::WriteAllText({psquote(WIN_SHUTDOWN_MARKER)}, {psquote(mk)}, [Text.UTF8Encoding]::new($false))",
                timeout=15,
            )
            result['shutdown_action'] = 'armed_shutdown_when_idle'
            result['telemetry'] = telemetry
            return result
        result['shutdown_action'] = 'skipped_busy'
        result['telemetry'] = telemetry
        return result

    if args.shutdown_now:
        confirm = immediate_shutdown_and_confirm()
        with_lease_lock(lambda d: (d.update(auto_woken=False, pending_shutdown_at=None), True))
        result['shutdown_action'] = 'shutdown_confirmed'
        result['shutdown'] = confirm
        return result

    sched = schedule_grace_shutdown(args.grace)
    with_lease_lock(lambda d: (d.update(pending_shutdown_at=now_iso()), True))
    result['shutdown_action'] = 'grace_shutdown_scheduled'
    result['shutdown'] = sched
    return result


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog='pcctl', description='Use a Windows PC on the LAN as a compute worker')
    sub = p.add_subparsers(dest='cmd', required=True)

    sub.add_parser('status', help='Reachability, GPU/RAM telemetry and active leases')
    sub.add_parser('doctor', help='Check hub power settings and the way to the worker (exit 1 if unhealthy)')

    pwr = sub.add_parser('power', help='Turn the worker on or off without creating a lease')
    pwr.add_argument('action', choices=('on', 'off'))
    pwr.add_argument('--force-leases', action='store_true', help='Allow power off even if leases exist')

    acq = sub.add_parser('acquire', help='Acquire compute lease (wakes PC if offline)')
    acq.add_argument('--reason', required=True, help='Short task description')
    acq.add_argument('--ttl', type=int, default=60, help='Lease TTL in minutes (default 60)')
    acq.add_argument('--ignore-protected', action='store_true', help='Acquire even while protected processes run')

    run = sub.add_parser('run', help='Run a short command (WSL2 by default, or Windows PowerShell)')
    run.add_argument('command', help='Command string to execute')
    run.add_argument('--target', choices=('wsl', 'win'), default='wsl')
    run.add_argument('--workdir', default=None, help='Working directory on target')
    run.add_argument('--bg', action='store_true', help='Run detached in background and return job_id')
    run.add_argument('--group', default=None, help='Optional queue group when --bg is set (default: unlimited)')
    run.add_argument('--priority', choices=('Normal', 'BelowNormal'), default=None)
    run.add_argument('--label', default='')
    run.add_argument('--no-telemetry', action='store_true', help='Disable background GPU/CPU telemetry sampling')
    run.add_argument('--timeout', type=int, default=120, help='Sync timeout seconds')

    smt = sub.add_parser('submit', help='Submit a queued background job with resource-group arbitration & dependencies')
    smt.add_argument('command', help='Command string to execute')
    smt.add_argument('--target', choices=('win', 'wsl'), default='win', help='Execution target (default: win)')
    smt.add_argument('--group', default=None, help='Resource group: gpu, cpu, io, wsl, default, unlimited')
    smt.add_argument('--workdir', default=None, help='Working directory on target')
    smt.add_argument('--after', action='append', default=[], help='Upstream job_id(s), comma-separated or repeated')
    smt.add_argument('--after-mode', choices=('ok', 'any'), default='ok', help='Run only if deps succeed (ok) or after any exit (any)')
    smt.add_argument('--priority', choices=('Normal', 'BelowNormal'), default=None)
    smt.add_argument('--label', default='', help='Human-readable job label')
    smt.add_argument('--progress-glob', default='', help='Windows file glob to track output progress (e.g. D:\\...\\frame_*.png)')
    smt.add_argument('--progress-total', type=int, default=0, help='Expected total output files for progress tracking')
    smt.add_argument('--no-telemetry', action='store_true', help='Disable background GPU/CPU telemetry sampling')

    dag = sub.add_parser('dag', help='Submit or inspect a multi-step DAG pipeline in one call')
    dag_sub = dag.add_subparsers(dest='dag_cmd', required=True)
    dag_s = dag_sub.add_parser('submit', help='Submit a JSON DAG pipeline file (or "-" for stdin)')
    dag_s.add_argument('file', help='Path to pipeline JSON file or "-" for stdin')
    dag_st = dag_sub.add_parser('status', help='Check status of all jobs in a DAG')
    dag_st.add_argument('dag_id')

    wt = sub.add_parser('wait', help='Block locally until job(s) or DAG finish or hit an anomaly (zero LLM turns)')
    wt.add_argument('job_ids', nargs='*', help='One or more job_ids to watch')
    wt.add_argument('--dag', default=None, help='Watch all jobs belonging to dag_id')
    wt.add_argument('--interval', type=int, default=10, help='Poll interval seconds (default 10)')
    wt.add_argument('--max-wait', type=int, default=3600, help='Max wait seconds before exit 124 (default 3600)')
    wt.add_argument('--any', action='store_true', help='Return as soon as any watched job finishes')
    wt.add_argument('--tail', type=int, default=40, help='Log tail lines returned on exit (default 40)')
    wt.add_argument('--no-anomaly', action='store_true', help='Disable fast-fail log/GPU/stall anomaly checks')
    wt.add_argument('--fail-pattern', default=DEFAULT_FAIL_PATTERN, help='Regex in output.log that triggers fast-fail exit 2')
    wt.add_argument('--min-gpu-util', type=float, default=10.0, help='GPU util %% below which low-GPU timer ticks')
    wt.add_argument('--min-gpu-power', type=float, default=35.0, help='GPU power W below which low-GPU timer ticks')
    wt.add_argument('--low-gpu-secs', type=int, default=90, help='Sustained low-GPU seconds to trigger exit 3')
    wt.add_argument('--warmup-secs', type=int, default=60, help='Warmup grace seconds after running before low-GPU checks')
    wt.add_argument('--stall-secs', type=int, default=300, help='Seconds without progress_glob increase before exit 4 (0=off)')

    tp = sub.add_parser('top', help='Show live GPU/CPU/queue telemetry or detailed telemetry for one job')
    tp.add_argument('--job', default=None, help='Inspect detailed telemetry summary for a specific job_id')
    tp.add_argument('--limit', type=int, default=8, help='Recent jobs to summarize (default 8)')
    tp.add_argument('--tail', type=int, default=40, help='Log tail lines when --job is set')

    grp = sub.add_parser('groups', help='View or update PC-side resource group concurrency limits')
    grp.add_argument('--set', action='append', default=[], help='Update limit, e.g. --set gpu=1 --set cpu=2')

    job = sub.add_parser('job', help='Inspect background job status, telemetry, and log tail')
    job.add_argument('job_id')
    job.add_argument('--tail', type=int, default=80)

    jobs = sub.add_parser('jobs', help='List recent and running background jobs')
    jobs.add_argument('--limit', type=int, default=20)

    can = sub.add_parser('cancel', help='Terminate a background job')
    can.add_argument('job_id')

    prn = sub.add_parser('prune-jobs', help='Remove finished job folders older than N days')
    prn.add_argument('--days', type=int, default=7)

    syn = sub.add_parser('sync', help='Stream-sync files/dirs with Windows NTFS (direct tar.exe) or WSL2')
    syn.add_argument('direction', choices=('push', 'pull'))
    syn.add_argument('local')
    syn.add_argument('remote')
    syn.add_argument('--target', choices=('auto', 'win', 'wsl'), default='auto', help='Target filesystem (default: auto-detect from remote path)')
    syn.add_argument('--incremental', action='store_true', help='Push only new/changed files (compare size+mtime)')
    syn.add_argument('--exclude', action='append', default=[], help='Additional glob patterns to exclude')
    syn.add_argument('--no-default-excludes', action='store_true', help='Do not exclude .git/__pycache__/.DS_Store/*.pyc')
    syn.add_argument('--no-compress', action='store_true', help='Skip gzip (faster on LAN for MP4/PNG/ZIP/blend)')
    syn.add_argument('--timeout', type=int, default=600)

    rel = sub.add_parser('release', help='Release compute lease and manage smart shutdown')
    rel.add_argument('lease_id', nargs='?', default=None)
    rel.add_argument('--all', action='store_true', help='Release all active leases')
    rel.add_argument('--grace', type=int, default=180, help='Grace period seconds before auto-shutdown (default 180)')
    rel.add_argument('--shutdown-now', action='store_true', help='Shut down immediately and verify the PC is off')
    rel.add_argument('--shutdown-when-idle', action='store_true', help='If jobs are still queued/running, arm PC to shut down once idle')
    rel.add_argument('--no-shutdown', action='store_true', help='Release lease without shutting down')

    return p


def main() -> None:
    args = build_parser().parse_args()
    configure()
    if args.cmd == 'status':
        emit(cmd_status(args))
    elif args.cmd == 'doctor':
        res = cmd_doctor(args)
        emit(res)
        sys.exit(0 if res['healthy'] else 1)
    elif args.cmd == 'power':
        emit(cmd_power(args))
    elif args.cmd == 'acquire':
        emit(cmd_acquire(args))
    elif args.cmd == 'run':
        emit(cmd_run(args))
    elif args.cmd == 'submit':
        emit(cmd_submit(args))
    elif args.cmd == 'dag':
        emit(cmd_dag(args))
    elif args.cmd == 'wait':
        res, rc = cmd_wait(args)
        emit(res)
        sys.exit(rc)
    elif args.cmd == 'top':
        emit(cmd_top(args))
    elif args.cmd == 'groups':
        emit(cmd_groups(args))
    elif args.cmd == 'job':
        emit(cmd_job(args))
    elif args.cmd == 'jobs':
        emit(cmd_jobs(args))
    elif args.cmd == 'cancel':
        emit(cmd_cancel(args))
    elif args.cmd == 'prune-jobs':
        emit(cmd_prune_jobs(args))
    elif args.cmd == 'sync':
        emit(cmd_sync(args))
    elif args.cmd == 'release':
        if not args.all and not args.lease_id:
            raise ValueError('Provide lease_id or --all')
        emit(cmd_release(args))


def cli() -> None:
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        emit({'error': str(exc) or type(exc).__name__, 'at': now_iso()})
        sys.exit(1)


if __name__ == '__main__':
    cli()
