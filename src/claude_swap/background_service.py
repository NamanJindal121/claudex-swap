"""Per-user login registration for the shared worker. Never invoke a shell with user input."""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys

from .exceptions import ConfigError
from .fsutil import atomic_write_bytes, is_link
from .launch_agent import resolve_program

UNIT = 'cswap-auto.service'
LABEL = 'com.cswap.background'
MARK = 'Managed by claudex-swap background'


def _run(*args, optional=False, env=None):
    result = subprocess.run(args, capture_output=True, text=True, errors='replace', timeout=30, env=env)
    if result.returncode and not optional:
        raise ConfigError(f'{args[0]} failed: {result.stderr.strip()[:300] or result.returncode}')
    return result.returncode == 0


def _environment():
    # Login managers don't source interactive shell profiles. Keep only absolute
    # PATH entries and the directory overrides needed to locate the same accounts.
    env = {key: os.path.abspath(os.path.expanduser(os.environ[key])) for key in (
        'CODEX_HOME', 'XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'CLAUDE_CONFIG_DIR',
        'CLAUDE_SECURESTORAGE_CONFIG_DIR') if os.environ.get(key)}
    env['PATH'] = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
    return env


def _quote(value):
    if any(ord(ch) < 32 for ch in value):
        raise ConfigError('Control character in service path.')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def _unit(program, env):
    command = ' '.join(_quote(arg).replace('$', '$$') for arg in program)
    assignments = ''.join('Environment=' + _quote(k + '=' + v) + '\n' for k, v in env.items())
    return f'''# {MARK}
[Unit]
Description=cswap account automation
After=network.target

[Service]
Type=simple
{assignments}ExecStart={command}
Restart=on-failure
RestartSec=10
TimeoutStopSec=90
UMask=0077

[Install]
WantedBy=default.target
'''.encode()


def _unix(path, contents, enable, apply):
    if is_link(path):
        raise ConfigError(f'Refusing linked service definition: {path}')
    previous = path.read_bytes() if path.exists() else None
    if previous is not None and MARK.encode() not in previous:
        raise ConfigError(f'Refusing to replace an unrelated service: {path}')
    if not enable and previous is None:
        return
    changed = contents != previous
    if enable and changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, contents, follow_symlinks=False)
    try:
        apply(enable, changed, previous is not None)
    except Exception:
        if enable and changed:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, previous, follow_symlinks=False)
        raise
    if not enable:
        path.unlink(missing_ok=True)


def _systemd(enable, changed, existing):
    ctl = ('systemctl', '--user')
    if not enable:
        _run(*ctl, 'disable', '--now', UNIT)
        return
    if changed:
        _run(*ctl, 'daemon-reload')
    _run(*ctl, 'enable', UNIT)
    try:
        _run(*ctl, 'restart' if changed and existing else 'start', UNIT)
    except Exception:
        if not existing:
            _run(*ctl, 'disable', UNIT, optional=True)
        raise


def _mac(path, enable, changed, existing):
    domain = f'gui/{os.getuid()}'
    target = f'{domain}/{LABEL}'
    loaded = _run('launchctl', 'print', target, optional=True)
    if loaded and not existing:
        raise ConfigError(f'Another service uses {LABEL}')
    if loaded and (not enable or changed):
        _run('launchctl', 'bootout', target)
        loaded = False
    if enable and not loaded:
        _run('launchctl', 'bootstrap', domain, str(path))
    elif enable:
        _run('launchctl', 'kickstart', target)


# Task Scheduler runs in the current user's interactive session, not as SYSTEM.
# No user-supplied value is interpolated into the PowerShell source.
_WINDOWS = r'''
$ErrorActionPreference = 'Stop'
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'cswap-background-' + $user.User.Value
$task = Get-ScheduledTask -TaskPath '\' -TaskName $name -ErrorAction SilentlyContinue
if ($task -and $task.Description -ne $env:CSWAP_MARK) {throw 'Unrelated scheduled task'}
if ($env:CSWAP_ENABLE -eq '0') {
    if ($task) {
        Stop-ScheduledTask -InputObject $task
        Unregister-ScheduledTask -InputObject $task -Confirm:$false
    }
    exit 0
}
if (!$task -or $task.Actions[0].Execute -ne $env:CSWAP_EXE -or $task.Actions[0].Arguments -ne $env:CSWAP_ARGS) {
    $action = New-ScheduledTaskAction -Execute $env:CSWAP_EXE -Argument $env:CSWAP_ARGS
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user.Name
    $principal = New-ScheduledTaskPrincipal -UserId $user.Name -LogonType Interactive -RunLevel Limited
    $opts = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $name -Description $env:CSWAP_MARK -Action $action -Trigger $trigger -Principal $principal -Settings $opts -Force | Out-Null
}
Start-ScheduledTask -TaskName $name
'''


def register(enable):
    program = [*resolve_program(), 'background', 'run']
    if sys.argv[0].endswith('__main__.py'):
        program = [sys.executable, '-I', '-m', 'claude_swap', 'background', 'run']
    env = _environment()
    if sys.platform.startswith('linux'):
        base = Path(env.get('XDG_CONFIG_HOME', Path.home() / '.config'))
        _unix(base / 'systemd/user' / UNIT, _unit(program, env), enable, _systemd)
    elif sys.platform == 'darwin':
        path = Path.home() / 'Library/LaunchAgents' / (LABEL + '.plist')
        content = plistlib.dumps(dict(Label=LABEL, ProgramArguments=program, EnvironmentVariables=env,
                                      RunAtLoad=True, KeepAlive={'SuccessfulExit': False}, Comment=MARK))
        _unix(path, content, enable, lambda *args: _mac(path, *args))
    elif sys.platform == 'win32':
        python = Path(sys.executable).with_name('pythonw.exe')
        args = ['-I', '-m', 'claude_swap', 'background', 'run', '--directories', json.dumps(env)]
        _run('powershell.exe', '-NoProfile', '-NonInteractive', '-Command', _WINDOWS,
             env=dict(os.environ, CSWAP_MARK=MARK, CSWAP_ENABLE=str(int(enable)),
                      CSWAP_EXE=str(python), CSWAP_ARGS=subprocess.list2cmdline(args)))
    else:
        raise ConfigError('No supported per-user login service on this platform.')
