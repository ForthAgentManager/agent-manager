"""Approval and detached process control for Agent Manager runs."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from datetime import datetime, timezone

from . import HUB_ROOT, am_run
from .runfile import check_run_file
from .state import atomic_write_json, dispatch_lock, ensure_worktree, is_pid_alive


def _now():
    return datetime.now(timezone.utc).isoformat()


def _path_and_key(path):
    path = Path(path).resolve()
    name = path.name[:-7] if path.name.endswith('.run.py') else path.stem
    digest = hashlib.sha256(str(path).encode('utf-8')).hexdigest()[:8]
    return path, f'{name}-{digest}'


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_json(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _refuse(code, message, **extra):
    return {'ok': False, 'reasons': [{'code': code, 'message': message}], **extra}


def approve_run(path, *, state_dir, checks_dir, lanes=None):
    path, key = _path_and_key(path)
    with dispatch_lock(Path(state_dir)):
        result = check_run_file(path, state_dir=state_dir, checks_dir=checks_dir, lanes=lanes)
        if not result['ok']:
            return {'ok': False, 'reasons': result['reasons']}
        digest = _digest(path)
        atomic_write_json(Path(state_dir) / 'runs' / key / 'approval.json',
                          {'path': str(path), 'sha256': digest, 'approved_at': _now()})
    return {'ok': True, 'sha256': digest, 'run_key': key}


def _launch(cmd, cwd, log_path):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS) if os.name == 'nt' else 0
    with log_path.open('ab') as log:
        kwargs = dict(cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                      start_new_session=os.name != 'nt')
        try:
            proc = subprocess.Popen(cmd, creationflags=flags | (0x01000000 if os.name == 'nt' else 0), **kwargs)
        except OSError:
            proc = subprocess.Popen(cmd, creationflags=flags, **kwargs)
    return proc.pid


RUNTIME_FLAGS = ('--host', '--lanes', '--hub-config', '--hosts-dir', '--user-lanes')


def start_run(path, *, state_dir, checks_dir, from_step=None, launcher=None,
              alive_fn=is_pid_alive, worktree_fn=ensure_worktree, runtime=None, lanes=None):
    """Start an approved run detached in a fresh worktree.

    ``runtime`` maps am_run runtime flags (RUNTIME_FLAGS) to values, so the runner's
    step packets use the same lanes, hub config and host as this command.
    """
    path, key = _path_and_key(path)
    # The runner starts in HUB_ROOT, so relative paths from the caller's folder must be resolved here.
    state_dir = Path(state_dir).resolve()
    checks_dir = Path(checks_dir).resolve() if checks_dir is not None else None
    run_dir = state_dir / 'runs' / key
    with dispatch_lock(state_dir):
        approval = _read_json(run_dir / 'approval.json')
        if not approval:
            return _refuse('not_approved', 'Run file has not been approved')
        try:
            digest = _digest(path)
        except OSError:
            return _refuse('changed_since_approval', 'Run file cannot be read')
        if approval.get('path') != str(path) or approval.get('sha256') != digest:
            return _refuse('changed_since_approval', 'Run file changed since approval')
        checked = check_run_file(path, state_dir=state_dir, checks_dir=checks_dir, lanes=lanes)
        if not checked['ok']:
            return _refuse('check_failed', 'Run file validation failed', check_reasons=checked['reasons'])
        state = _read_json(run_dir / 'state.json')
        pid = state.get('pid')
        if isinstance(pid, int) and alive_fn(pid):
            return _refuse('already_running', 'Run is already running')
        try:
            data = am_run.load_run_file(path)
            if from_step is not None and from_step not in [step['id'] for step in data['STEPS']]:
                return _refuse('unknown_step', f'Unknown step: {from_step}')
            worktree, branch = worktree_fn(state_dir, data['PROJECT'], 'am-' + key)
            worktree = Path(worktree).resolve()
            if worktree == Path(data['PROJECT']).resolve():
                return _refuse('no_worktree', 'Worktree is the project checkout')
        except (OSError, ValueError, RuntimeError, TypeError, KeyError, subprocess.SubprocessError) as exc:
            return _refuse('no_worktree', f'Cannot create worktree: {exc}')
        cmd = [sys.executable, '-B', '-m', 'dispatch.am_run', str(path), '--workspace', str(worktree)]
        cmd.extend(['--state-dir', str(state_dir)])
        if checks_dir is not None:
            cmd.extend(['--checks-dir', str(checks_dir)])
        for flag, value in (runtime or {}).items():
            if flag not in RUNTIME_FLAGS:
                raise ValueError(f'Unknown runtime flag: {flag}')
            if value is not None:
                cmd.extend([flag, str(value)])
        if from_step is not None:
            cmd.extend(['--from', from_step])
        pid = (launcher or _launch)(cmd, str(HUB_ROOT), run_dir / 'runner.log')
        atomic_write_json(run_dir / 'state.json', {'pid': pid, 'started_at': _now(),
                          'worktree': str(worktree), 'branch': branch, 'from_step': from_step,
                          'status': 'running'})
    return {'ok': True, 'pid': pid, 'worktree': str(worktree), 'branch': branch, 'run_key': key}


def run_status(path, *, state_dir, alive_fn=is_pid_alive):
    path, key = _path_and_key(path)
    run_dir = Path(state_dir) / 'runs' / key
    approval = _read_json(run_dir / 'approval.json')
    state = _read_json(run_dir / 'state.json')
    try:
        current = bool(approval) and approval.get('path') == str(path) and approval.get('sha256') == _digest(path)
    except OSError:
        current = False
    stem = path.with_suffix('')
    json_path = stem.with_suffix(stem.suffix + '.jsonl')
    records = []
    try:
        with json_path.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        pass
    pid = state.get('pid')
    last = records[-1] if records else {}
    if state.get('status') == 'stopped_by_user':
        status = 'stopped_by_user'
    elif not state:
        status = 'not_started'
    elif isinstance(pid, int) and alive_fn(pid):
        status = 'running'
    elif last.get('status') in ('halted', 'quota'):
        status = last['status']
    elif records:
        status = 'finished'
    else:
        status = 'exited'
    current_step = None
    if status == 'running':
        try:
            ids = [step['id'] for step in am_run.load_run_file(path)['STEPS']]
            if records and last.get('step') in ids:
                index = ids.index(last['step']) + 1
            elif state.get('from_step') in ids:
                index = ids.index(state['from_step'])
            else:
                index = 0
            if index < len(ids):
                current_step = ids[index]
        except (ValueError, KeyError, TypeError):
            pass
    return {'run_key': key, 'approved': bool(approval), 'approval_current': current,
            'state': status, 'pid': pid, 'worktree': state.get('worktree'), 'steps': records,
            'current_step': current_step,
            'nudges_total': sum(r.get('nudges', 0) for r in records if isinstance(r.get('nudges', 0), (int, float))),
            'why': last.get('problem') if status in ('halted', 'quota') else None}


def _read_jsonl(path):
    items = []
    try:
        with path.open(encoding='utf-8') as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict):
                    items.append(item)
    except OSError:
        pass
    return items


def note_run_step(path, step_id, *, state_dir, outcome, verification, notes='', outcome_by='coordinator', now_fn=None):
    path, key = _path_and_key(path)
    try:
        data = am_run.load_run_file(path)
        ids = [step['id'] for step in data['STEPS']]
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return _refuse('invalid_run', f'Cannot load run file: {exc}')
    if step_id not in ids:
        return _refuse('unknown_step', f'Unknown step: {step_id}')
    if not verification.strip():
        return _refuse('no_verification', 'Verification must not be empty')
    with dispatch_lock(Path(state_dir)):
        outcome_path = Path(state_dir) / 'runs' / key / 'outcomes.jsonl'
        outcome_path.parent.mkdir(parents=True, exist_ok=True)
        timestamp = (now_fn() if now_fn is not None else datetime.now(timezone.utc))
        if isinstance(timestamp, datetime):
            timestamp = timestamp.astimezone(timezone.utc).isoformat()
        item = {'step': step_id, 'outcome': outcome, 'verification': verification,
                'notes': notes, 'outcome_by': outcome_by, 'time': timestamp}
        with outcome_path.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(item) + '\n')
    return {'ok': True, 'run_key': key, 'step': step_id, 'outcome': outcome}


def run_report(path, *, state_dir):
    path, key = _path_and_key(path)
    try:
        data = am_run.load_run_file(path)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        return _refuse('invalid_run', f'Cannot load run file: {exc}')
    stem = path.with_suffix('')
    records = _read_jsonl(stem.with_suffix(stem.suffix + '.jsonl'))
    outcomes = _read_jsonl(Path(state_dir) / 'runs' / key / 'outcomes.jsonl')
    latest_records = {item.get('step'): item for item in records if isinstance(item.get('step'), str)}
    latest_outcomes = {item.get('step'): item for item in outcomes if isinstance(item.get('step'), str)}
    rows = []
    for step in data['STEPS']:
        sid = step['id']
        record = latest_records.get(sid)
        review = latest_outcomes.get(sid)
        status = record.get('status', 'not_run') if record is not None else 'not_run'
        commits = record.get('commits', []) if record is not None else []
        if not isinstance(commits, list):
            commits = []
        rows.append({'step': sid, 'ran': record is not None, 'status': status,
                     'finished': status == 'finished',
                     'nudges': record.get('nudges', 0) if record is not None else 0,
                     'minutes': record.get('minutes', 0) if record is not None else 0,
                     'commits': commits,
                     'review_range': f'{commits[0]}^..{commits[-1]}' if commits else None,
                     'lane': record.get('lane') if record is not None else None,
                     'model': record.get('model') if record is not None else None,
                     'problem': record.get('problem') if record is not None else None,
                     'outcome': review.get('outcome') if review is not None else None,
                     'outcome_by': review.get('outcome_by') if review is not None else None,
                     'verified': review is not None})
    finished = sum(row['finished'] for row in rows)
    totals = {'steps': len(rows), 'finished': finished, 'not_finished': len(rows) - finished,
              'not_run': sum(not row['ran'] for row in rows),
              'nudges': sum(row['nudges'] for row in rows if isinstance(row['nudges'], (int, float))),
              'minutes': sum(row['minutes'] for row in rows if isinstance(row['minutes'], (int, float))),
              'unverified': sum(row['ran'] and not row['verified'] for row in rows)}
    return {'run_key': key, 'state': run_status(path, state_dir=state_dir)['state'],
            'steps': rows, 'totals': totals}


def _kill(pid):
    if os.name == 'nt':
        # check=False: the run may exit on its own between the liveness check and the kill.
        subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'], check=False, capture_output=True)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass


def stop_run(path, *, state_dir, killer=None, alive_fn=is_pid_alive):
    _, key = _path_and_key(path)
    state_dir = Path(state_dir)
    state_path = state_dir / 'runs' / key / 'state.json'
    with dispatch_lock(state_dir):
        state = _read_json(state_path)
        pid = state.get('pid')
        if not isinstance(pid, int) or not alive_fn(pid):
            return _refuse('not_running', 'Run is not running')
        (killer or _kill)(pid)
        state['status'] = 'stopped_by_user'
        state['stopped_at'] = _now()
        atomic_write_json(state_path, state)
    return {'ok': True, 'run_key': key, 'pid': pid}
