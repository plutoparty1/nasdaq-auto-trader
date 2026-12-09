"""Supervise one explicitly configured local release, including its worker."""
from __future__ import annotations

import http.client
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from datetime import datetime


def request(port, method, path, payload=None, token=None):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=8)
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['X-Pocket-Token'] = token
    try:
        connection.request(method, path, json.dumps(payload) if payload is not None else None, headers)
        response = connection.getresponse()
        return response.status, response.read(1_000_000).decode('utf-8')
    finally:
        connection.close()


def probe(port):
    try:
        status, body = request(port, 'GET', '/api/health')
    except (OSError, http.client.HTTPException):
        return 'absent', {}
    try:
        health = json.loads(body)
    except ValueError:
        return 'foreign', {}
    if status != 200 or not isinstance(health, dict) or health.get('service') != 'NasdaqPocket':
        return 'foreign', {}
    return ('healthy' if health.get('worker_alive') is True else 'unhealthy'), health


def request_restart(port):
    status, body = request(port, 'GET', '/runtime.js')
    prefix = 'window.POCKET_RUNTIME='
    if status != 200 or not body.startswith(prefix):
        return False
    token = json.loads(body[len(prefix):].rstrip(';')).get('token')
    if not isinstance(token, str) or not token:
        return False
    return request(port, 'POST', '/api/server/restart', {}, token)[0] == 200


def matches_release(health, build_id, source_digest):
    return (health.get('service') == 'NasdaqPocket'
            and health.get('build_id') == build_id
            and health.get('source_sha256') == source_digest
            and type(health.get('pid')) is int and health['pid'] > 0)


def stop_owned_child(child):
    """Terminate only our still-running Popen tree, including Windows venv shim."""
    if child.poll() is not None:return
    if os.name=='nt':
        subprocess.run(['taskkill','/PID',str(child.pid),'/T','/F'],
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),timeout=20,check=False)
    else:child.terminate()
    child.wait(timeout=15)


def main():
    home = Path(os.environ.get('NASDAQ_APP_HOME', Path(__file__).resolve().parent.parent)).resolve()
    config = json.loads((home / 'server-settings.json').read_text(encoding='utf-8'))
    release = (home / config['release_dir']).resolve()
    profile = (home / config['production_dir']).resolve()
    broker = (home / config['original_data']).resolve()
    python = (home / config.get('python_path', '.venv/Scripts/python.exe')).resolve()
    port = int(config.get('port', 8765))
    source_digest=hashlib.sha256(b''.join(p.name.encode()+p.read_bytes()
        for p in sorted((release/'nasdaq_auto_trader').rglob('*.py')))).hexdigest()
    if not all(p.exists() for p in (release, profile, broker, python)):
        raise RuntimeError('configured_runtime_missing')
    logs = home / '.pocket-state'
    logs.mkdir(parents=True, exist_ok=True)
    lock = (logs / 'watchdog.lock').open('a+b')
    if lock.seek(0,2)==0:
        lock.write(b'0'); lock.flush()
    lock.seek(0)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return
    child = None
    spawned_at = 0.0
    if os.name == 'nt':
        import ctypes
        # Keep the system awake while supervised; the display may still sleep.
        # Explicit user sleep, shutdown and power loss cannot be overridden.
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    try:
        with (logs / 'web-server.log').open('ab') as out, (logs / 'web-server-error.log').open('ab') as err:
            while True:
                state, health = probe(port)
                if state == 'foreign':
                    raise RuntimeError('port_in_use_by_unidentified_service')
                if state != 'absent' and not matches_release(health,config['build_id'],source_digest):
                    raise RuntimeError('running_service_release_mismatch;run_production_launcher')
                if state == 'healthy':
                    time.sleep(10)
                    continue
                if state == 'unhealthy':
                    try:
                        started = datetime.fromisoformat(health['started_at'])
                        age = (datetime.now(started.tzinfo) - started).total_seconds()
                    except (ValueError, KeyError, TypeError):
                        age = 999
                    if age < 60:
                        time.sleep(10)
                        continue
                    try:
                        request_restart(port)
                    except (ValueError, OSError, http.client.HTTPException):
                        pass
                    time.sleep(3)
                    if probe(port)[0] != 'absent':
                        # Never terminate an arbitrary listener or PID.
                        if child is None or child.poll() is not None:
                            raise RuntimeError('identified_service_requires_manual_restart')
                        stop_owned_child(child)
                if child is not None and child.poll() is None:
                    if time.monotonic() - spawned_at < 90:
                        time.sleep(10)
                        continue
                    stop_owned_child(child)
                # Every restart verifies the manifest again before importing code.
                child = subprocess.Popen([str(python), '-X', 'utf8', str(home/'launch.py')],
                    cwd=release, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                spawned_at = time.monotonic()
                time.sleep(10)
    finally:
        if os.name == 'nt':
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        lock.close()


if __name__ == '__main__':
    main()
