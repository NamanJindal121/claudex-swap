"""One user worker supervising independent features. No account lock spans a wait."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from contextlib import contextmanager

from . import paths, settings
from .background_service import register
from .exceptions import ConfigError
from .fsutil import atomic_write_bytes
from .locking import FileLock

PING = 'codex.autoPing'
CODEX = 'codex.backgroundSwitch'
CLAUDE = 'claude.backgroundSwitch'
KEYS = (PING, CODEX, CLAUDE)
HEARTBEAT = 'background-status.json'
FOREGROUND = 'ping-foreground-only'


def enabled(root):
    codex = settings.load_codex_settings(root)
    claude = settings.load_claude_settings(root)
    ping = codex.auto_ping and not (root / FOREGROUND).exists()
    return {key for key, on in [(PING, ping), (CODEX, codex.background_switch),
                                (CLAUDE, claude.background_switch)] if on}


def _validate(root, features):
    if PING in features and not settings.load_codex_settings(root).ping_model:
        raise ConfigError('Set codex.pingModel before enabling Auto Ping; disable Auto Ping before clearing it.')
    if features & {PING, CODEX} and not shutil.which('codex'):
        raise ConfigError('Cannot find codex on PATH.')


@contextmanager
def changing(root, key, foreground_only=False):
    """Apply a config mutation and reconcile registration before reporting success."""
    if key not in (*KEYS, 'codex.pingModel'):
        yield
        return
    with FileLock(root / 'background-config.lock'):
        path = settings.settings_write_path(root)
        previous = path.read_bytes() if path.exists() else None
        marker = root / FOREGROUND
        was_manual = marker.exists()
        before = enabled(root)
        yield
        if key == PING:
            if foreground_only:
                atomic_write_bytes(marker, b'', follow_symlinks=False)
            else:
                marker.unlink(missing_ok=True)
        after = enabled(root)
        if key == 'codex.pingModel' and PING not in after:
            return
        try:
            if after - before or key == 'codex.pingModel' or key in after:
                _validate(root, after)
            if key in after or after - before:
                register(True)
            elif key in KEYS and not after and (before or not foreground_only):
                register(False)
        except (ConfigError, OSError, subprocess.SubprocessError) as exc:
            if before - after:
                # Never re-enable an action the user explicitly stopped.
                raise ConfigError(f'Feature disabled; service cleanup failed: {exc}') from exc
            if was_manual and key == PING:
                atomic_write_bytes(marker, b'', follow_symlinks=False)
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write_bytes(path, previous)
            hint = ' For manual operation use config set --foreground-only.' if key == PING else ''
            raise ConfigError(f'Background setup failed: {exc}. Setting restored.{hint}') from exc


def _engine(key, root, report):
    if key == PING:
        from .codex.ping import AutoPing
        engine = AutoPing(report)
        return engine.run, engine.stop.set
    if key == CODEX:
        from .codex.auto import CodexAutoSwitch
        engine = CodexAutoSwitch(settings.load_settings(root), report)
        return engine.run, engine.stop
    from .autoswitch import AutoSwitchEngine
    from .switcher import ClaudeAccountSwitcher
    engine = AutoSwitchEngine(ClaudeAccountSwitcher(), settings.load_settings(root), report)
    return engine.run_loop, engine.stop


class Worker:
    def __init__(self, root):
        self.root = root
        self.jobs = {}
        self.errors = set()
        self.guard = threading.Lock()

    def report(self, key, event):
        with self.guard:
            if event.kind == 'error':
                self.errors.add(key)
            else:
                self.errors.discard(key)

    def reconcile(self, wanted):
        for key in self.jobs.keys() - wanted:
            thread, stop = self.jobs.pop(key)
            stop()
            thread.join()
            with self.guard:
                self.errors.discard(key)
        for key in wanted - self.jobs.keys():
            run, stop = _engine(key, self.root, lambda event, k=key: self.report(k, event))
            thread = threading.Thread(target=run, name=key)
            thread.start()
            self.jobs[key] = thread, stop
        if any(not job.is_alive() for job, _ in self.jobs.values()):
            raise ConfigError('Background task exited unexpectedly.')

    def run(self, stopping):
        status = self.root / HEARTBEAT
        with FileLock(self.root / 'background-worker.lock', timeout=0):
            try:
                while not stopping.is_set():
                    wanted = enabled(self.root)
                    if not wanted:
                        return
                    self.reconcile(wanted)
                    with self.guard:
                        data = dict(pid=os.getpid(), at=time.time(), tasks=sorted(self.jobs), errors=sorted(self.errors))
                    atomic_write_bytes(status, json.dumps(data).encode(), follow_symlinks=False)
                    stopping.wait(3)
            finally:
                self.reconcile(set())
                status.unlink(missing_ok=True)


def status(root):
    try:
        data = json.loads((root / HEARTBEAT).read_bytes())
        if 0 <= time.time() - data['at'] < 15:
            return data
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return None


def show_status(root):
    data = status(root)
    print('Background worker:', f"running (PID {data['pid']})" if data else 'no recent heartbeat')
    wanted = enabled(root)
    for key in KEYS:
        state = 'enabled, not running' if key in wanted else 'off'
        if key == PING and (root / FOREGROUND).exists() and settings.load_codex_settings(root).auto_ping:
            state = 'foreground only'
        if data and key in data['tasks']:
            state = 'running' if key not in data['errors'] else 'running, last event was an error'
        print(f'{key}: {state}')
    print('codex.pingModel:', settings.load_codex_settings(root).ping_model or 'not configured')


def main(argv):
    parser = argparse.ArgumentParser(prog='cswap background')
    parser.add_argument('action', choices=('status', 'run', 'sync'), nargs='?', default='status')
    parser.add_argument('--directories', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.directories:
        for key, value in json.loads(args.directories).items():
            if key in ('PATH', 'CODEX_HOME', 'XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'CLAUDE_CONFIG_DIR',
                       'CLAUDE_SECURESTORAGE_CONFIG_DIR'):
                os.environ[key] = value
    root = paths.get_backup_root()
    if args.action == 'status':
        show_status(root)
    elif args.action == 'sync':
        features = enabled(root)
        _validate(root, features)
        register(bool(features))
    else:
        stopping = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stopping.set())
        signal.signal(signal.SIGINT, lambda *_: stopping.set())
        Worker(root).run(stopping)
