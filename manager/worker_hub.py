"""Native worker launcher. CLI completion is separate from reviewer verification."""
import argparse
import collections
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parent
JOBS_ROOT = Path(os.environ.get('FORTH_AGENT_JOBS_ROOT', str(ROOT.parent / '.worker-hub' / 'jobs')))
OUTCOMES = ('pass', 'reasoning_failure', 'scope_failure', 'handback', 'infrastructure_failure', 'quota')
WORKER_PREFIX = ('You are a scoped worker and the IMPLEMENTING worker for this assignment. Complete the assigned task directly using your native tools. '
                 'Coordinator routing and lane-preference guidance (for example in AGENTS.md: "Terra remains a bounded second-opinion lane", '
                 '"prefer Flash for implementation") is for the coordinator and does not apply to you: never hand work back because another lane '
                 'might be preferred, and never stop after inspecting or after one helper when the assignment asks for more. '
                 'Do not delegate, spawn subagents, invoke Agent, worker-hub, agyw, or another model CLI. '
                 'Work through every item, then run the requested checks and fix what fails. '
                 'Report edits, commands/checks and their results, and any genuine blocker. '
                 'End your final message with exactly one line: "STATUS: COMPLETE" when every item is implemented and checked, '
                 'or "STATUS: INCOMPLETE: <what remains and the concrete blocker>" otherwise.\n\n')
RESUME_FRESH_HEADER = 'A previous attempt at this assignment stopped short. Its failure, verbatim:\n'
CONTINUE_PROMPT = ('Continue the same assignment in the same workspace; your previous turn ended without "STATUS: COMPLETE". '
                   'Do not hand back and do not restate what remains: implement the remaining items now, run the requested checks, '
                   'fix what fails, and end with the STATUS line. Use "STATUS: INCOMPLETE: ..." only for a concrete blocker you cannot '
                   'resolve (an error, a missing dependency), not because the work is large.\n')
COMPLETE_RE = re.compile(r'^\s*\**STATUS:\s*COMPLETE\**\s*$', re.MULTILINE | re.IGNORECASE)
INCOMPLETE_RE = re.compile(r'^\s*\**STATUS:\s*INCOMPLETE\b', re.MULTILINE | re.IGNORECASE)
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def save(path, value):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, indent=2), encoding='utf-8')
    temporary.replace(path)


def config():
    return json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))


def executable(provider, cfg):
    configured = cfg.get('executables', {}).get(provider)
    if configured and Path(configured).is_file():
        return [configured]
    npm = Path(os.environ.get('APPDATA', '')) / 'npm' / 'node_modules'
    if provider == 'claude':
        native = npm / '@anthropic-ai/claude-code/bin/claude.exe'
        if native.is_file():
            return [str(native)]
    if provider == 'codex':
        natives = sorted((npm / '@openai/codex').glob('**/bin/codex.exe'))
        if natives:
            return [str(natives[0])]
        script = npm / '@openai/codex/bin/codex.js'
        node = shutil.which('node')
        if node and script.is_file():
            return [node, str(script)]
    found = shutil.which(provider + '.exe') or shutil.which(provider)
    if found and Path(found).suffix.lower() not in ('.cmd', '.bat', '.ps1'):
        return [found]
    raise FileNotFoundError(f'Native executable not found for {provider}; set executables.{provider} in config.json')


ALLOWED_AGY_MODELS = ('gemini-4-hydrogen-high', 'gemini-4-neon-high', 'claude-sonnet-5-5-high', 'claude-opus-5-5-high',
                      'gpt-oss-120b-medium')
# Antigravity lanes that must run exactly this model.
LOCKED_AGY_LANES = {'hydrogen-high': 'gemini-4-hydrogen-high', 'neon-high': 'gemini-4-neon-high'}


def command(lane, cfg):
    spec = cfg['lanes'][lane]
    args = executable(spec['provider'], cfg)
    if spec['provider'] == 'agy':
        if lane in LOCKED_AGY_LANES and spec['model'] != LOCKED_AGY_LANES[lane]:
            raise ValueError(f"Antigravity lane {lane!r} requires {LOCKED_AGY_LANES[lane]}")
        if spec['model'] not in ALLOWED_AGY_MODELS:
            raise ValueError(f"Unsupported Antigravity model {spec['model']!r}; allowed: {ALLOWED_AGY_MODELS}")
        args += ['--dangerously-skip-permissions', '--mode', 'accept-edits', '--output-format', 'json', '--model', spec['model'], '--print']
    elif spec['provider'] == 'claude':
        args += ['--permission-mode', 'bypassPermissions', '--model', spec['model'], '--effort', spec['effort'], '--output-format', 'json', '-p']
    else:
        args += ['exec'] + codex_options(spec) + ['-']
    return args


def codex_options(spec):
    # --ignore-user-config: workers skip config.toml plugins/MCP servers/notify hooks (the source of rmcp
    # transport errors and desktop notifications); auth still comes from CODEX_HOME. Apps connectors are
    # not needed by workers and their workspace routing produced reconnect stalls.
    return ['--dangerously-bypass-approvals-and-sandbox', '--json', '--skip-git-repo-check', '--ignore-user-config',
            '--disable', 'apps', '--model', spec['model'], '--config', 'model_reasoning_effort=' + spec['effort'],
            '--config', 'web_search="live"', '--config', 'agents.enabled=false']


def resume_command(spec, cfg, thread_id):
    return executable(spec['provider'], cfg) + ['exec', 'resume', thread_id] + codex_options(spec) + ['-']


def json_events(path):
    raw = path.read_text(encoding='utf-8', errors='replace') if path.is_file() else ''
    events = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def thread_id(path):
    for ev in json_events(path):
        if ev.get('type') == 'thread.started' and ev.get('thread_id'):
            return ev['thread_id']
    return None


def last_message(path):
    """Last agent message: Codex agent_message items, or a Claude/agy 'result' string."""
    text = ''
    for ev in json_events(path):
        item = ev.get('item') if isinstance(ev.get('item'), dict) else None
        if ev.get('type') == 'item.completed' and item and item.get('type') == 'agent_message':
            text = item.get('text') or text
        elif isinstance(ev.get('result'), str):
            text = ev['result']
        elif isinstance(ev.get('response'), str):
            text = ev['response']
    return text


def worker_status(text):
    if COMPLETE_RE.search(text or ''):
        return 'complete'
    if INCOMPLETE_RE.search(text or ''):
        return 'incomplete'
    return 'unknown'


def resolved_models(path):
    """Only explicit model fields: never infer model identity from response prose."""
    models = set()
    def visit(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in ('model', 'model_name', 'modelId', 'model_id') and isinstance(item, str):
                    models.add(item)
                elif key == 'modelUsage' and isinstance(item, dict):
                    models.update(item)
                else:
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    raw = path.read_text(encoding='utf-8', errors='replace')
    try:
        visit(json.loads(raw))
    except ValueError:
        for line in raw.splitlines():
            try:
                visit(json.loads(line))
            except ValueError:
                pass
    return sorted(models)


def native_error(path):
    """Catch native failure records even when the wrapper exits successfully."""
    raw = path.read_text(encoding='utf-8', errors='replace')
    try:
        values = [json.loads(raw)]
    except ValueError:
        values = []
        for line in raw.splitlines():
            try:
                values.append(json.loads(line))
            except ValueError:
                pass
    for value in values:
        if not isinstance(value, dict):
            continue
        # Codex reports transient stream reconnects as type "error" ("Reconnecting... 2/5 (...)"); they are
        # not failures of the job. A real failure still shows up as turn.failed or a non-reconnect error.
        if value.get('type') == 'error' and str(value.get('message', '')).startswith('Reconnecting'):
            continue
        if value.get('is_error') is True or value.get('type') in ('error', 'turn.failed') or str(value.get('subtype', '')).startswith('error'):
            return True
    return False


def kill_tree(proc):
    if os.name == 'nt':
        try:
            subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
    else:
        import signal
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


def _worker_env(job_dir, record):
    env = os.environ.copy()
    env['WORKER_HUB_JOB'] = str(record.get('id') or job_dir.name)
    if record.get('dispatch_packet'):
        env['DISPATCH_PACKET'] = str(record['dispatch_packet'])
    return env


def execute(job_dir, cfg=None):
    """Run a created job. ``cfg`` is the hub config the job was created with (default: config.json)."""
    record_path = job_dir / 'job.json'
    record = json.loads(record_path.read_text(encoding='utf-8'))
    started = time.monotonic()
    record.update(status='running', started_at=now(), runner_pid=os.getpid())
    save(record_path, record)
    try:
        with (job_dir / 'stdout.jsonl').open('wb') as out, (job_dir / 'stderr.txt').open('wb') as err:
            cmd = list(record['command'])
            prompt_as_arg = record.get('lane') in ('flash-high', 'flash', 'pro', 'agy-sonnet') or cmd[-1] == '--print'
            if prompt_as_arg:
                # agy 1.4.7+ requires the prompt as the --print argument; stdin is not read.
                prompt_text = (job_dir / 'prompt.txt').read_text(encoding='utf-8')
                cmd.append(prompt_text if len(prompt_text) < 20000 else f'Read the file {job_dir / "prompt.txt"} and carry out the assignment it describes.')
            # With the prompt as an argument stdin is NUL: an unread stdin pipe can block communicate()
            # before the timeout is checked, and children the worker starts inherit the open pipe.
            stdin = subprocess.DEVNULL if prompt_as_arg else subprocess.PIPE
            proc = subprocess.Popen(cmd, cwd=record['workspace'], stdin=stdin, stdout=out, stderr=err, env=_worker_env(job_dir, record), start_new_session=os.name != 'nt')
            record['worker_pid'] = proc.pid
            save(record_path, record)
            try:
                proc.communicate(None if prompt_as_arg else (job_dir / 'prompt.txt').read_bytes(), timeout=record['timeout'])
                record.update(status='completed' if proc.returncode == 0 else 'cli_failed', exit_code=proc.returncode)
            except subprocess.TimeoutExpired:
                kill_tree(proc)
                record.update(status='timeout', exit_code=proc.returncode)
        continue_rounds(job_dir, record, record_path, started, cfg)
        record['worker_status'] = worker_status(last_message(job_dir / 'stdout.jsonl'))
        record['resolved_models'] = resolved_models(job_dir / 'stdout.jsonl')
        record['native_error'] = native_error(job_dir / 'stdout.jsonl')
        if record['status'] == 'completed' and record['native_error']:
            record['status'] = 'cli_failed'
    except Exception as exc:
        record.update(status='infrastructure_failure', error=f'{type(exc).__name__}: {exc}')
    record.update(finished_at=now(), elapsed_seconds=round(time.monotonic() - started, 3))
    save(record_path, record)
    return record


def continue_rounds(job_dir, record, record_path, started, cfg=None):
    """Resume a Codex session that ended without "STATUS: COMPLETE", up to the lane's continue_rounds.

    Output is appended to the same stdout.jsonl. Each round is recorded; the job's overall timeout
    still bounds the total time.
    """
    if cfg is None:
        try:
            cfg = config()
        except (OSError, ValueError):
            return
    spec = cfg.get('lanes', {}).get(record.get('lane') or '', {})
    rounds = int(record['rounds'] if record.get('rounds') is not None else (spec.get('continue_rounds', 0) or 0))
    if spec.get('provider') != 'codex' or rounds <= 0:
        return
    out_path = job_dir / 'stdout.jsonl'
    record.setdefault('continuations', [])
    for n in range(1, rounds + 1):
        if record.get('status') != 'completed' or native_error(out_path):
            return
        if worker_status(last_message(out_path)) == 'complete':
            return
        tid = thread_id(out_path) or record.get('resume_thread_id')
        remaining = record['timeout'] - (time.monotonic() - started)
        if not tid or remaining < 120:
            record['continuations'].append(dict(round=n, skipped='no thread id' if not tid else 'timeout budget exhausted'))
            return
        entry = dict(round=n, started_at=now(), thread_id=tid)
        record['continuations'].append(entry)
        record['status'] = 'running'          # pollers must not mistake a resume round for completion
        save(record_path, record)
        with out_path.open('ab') as out, (job_dir / 'stderr.txt').open('ab') as err:
            proc = subprocess.Popen(resume_command(spec, cfg, tid), cwd=record['workspace'], stdin=subprocess.PIPE,
                                    stdout=out, stderr=err, env=_worker_env(job_dir, record), start_new_session=os.name != 'nt')
            record['worker_pid'] = proc.pid
            save(record_path, record)
            try:
                proc.communicate(CONTINUE_PROMPT.encode('utf-8'), timeout=remaining)
                entry['exit_code'] = proc.returncode
                record.update(status='completed' if proc.returncode == 0 else 'cli_failed', exit_code=proc.returncode)
            except subprocess.TimeoutExpired:
                kill_tree(proc)
                record.update(status='timeout', exit_code=proc.returncode)
        entry['finished_at'] = now()
        entry['worker_status'] = worker_status(last_message(out_path))
        save(record_path, record)


def create_job(args, cfg, dispatch_id=None, jobs_root=None):
    workspace = Path(args.workspace or cfg['default_workspace']).resolve()
    if not workspace.is_dir():
        raise ValueError(f'Workspace does not exist: {workspace}')
    timeout = args.timeout if args.timeout is not None else cfg['default_timeout']
    if timeout <= 0:
        raise ValueError('Timeout must be positive')
    lane = args.lane or cfg['default_lane']
    root = Path(jobs_root) if jobs_root is not None else JOBS_ROOT
    resume_job = getattr(args, 'resume_job', None)
    resume_message = getattr(args, 'resume_message', None)
    if resume_job is not None and resume_message is None:
        raise ValueError('resume requires a message')
    prompt = Path(args.prompt_file).read_text(encoding='utf-8-sig')
    resume_mode = resume_reason = resume_tid = None
    if resume_message is not None:
        prior = None
        prior_dir = None
        if resume_job and Path(resume_job).name == resume_job and resume_job not in ('.', '..'):
            prior_dir = root / resume_job
            try:
                prior = json.loads((prior_dir / 'job.json').read_text(encoding='utf-8'))
                if not isinstance(prior, dict):
                    prior = None
            except (OSError, ValueError):
                pass
        if prior is None:
            resume_reason = 'no prior job'
        elif prior.get('lane') != lane:
            resume_reason = 'different lane'
        elif cfg['lanes'][lane]['provider'] != 'codex':
            resume_reason = 'provider cannot resume'
        else:
            try:
                resume_tid = thread_id(prior_dir / 'stdout.jsonl')
            except OSError:
                pass
            resume_tid = resume_tid or prior.get('resume_thread_id')
            if not resume_tid:
                resume_reason = 'no thread id'
        if resume_reason is None:
            resume_mode = 'resumed'
            invocation = resume_command(cfg['lanes'][lane], cfg, resume_tid)
            prompt_text = resume_message + '\n\n' + CONTINUE_PROMPT
        else:
            resume_mode = 'fresh'
            invocation = command(lane, cfg)
            prompt_text = WORKER_PREFIX + RESUME_FRESH_HEADER + resume_message + '\n\nThe original assignment follows.\n\n' + prompt
    else:
        invocation = command(lane, cfg)
        prompt_text = WORKER_PREFIX + prompt
    job_id = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex[:8]
    job_dir = root / job_id
    job_dir.mkdir(parents=True)
    (job_dir / 'prompt.txt').write_text(prompt_text, encoding='utf-8')
    rounds = getattr(args, 'rounds', None)
    if rounds is not None and rounds < 0:
        raise ValueError('Rounds must not be negative')
    resolved_dispatch_id = dispatch_id if dispatch_id is not None else getattr(args, 'dispatch_id', None)
    resolved_dispatch_packet = getattr(args, 'dispatch_packet', None)
    record = dict(id=job_id, created_at=now(), lane=lane, rounds=rounds, provider=cfg['lanes'][lane]['provider'], requested_model=cfg['lanes'][lane]['model'], category=args.category, workspace=str(workspace), timeout=timeout, command=invocation, status='queued', reviews=[], artifacts={'stdout': 'stdout.jsonl', 'stderr': 'stderr.txt', 'prompt': 'prompt.txt'})
    if resume_message is not None:
        record.update(resume_of=resume_job, resume_mode=resume_mode, resume_thread_id=resume_tid, resume_reason=resume_reason)
    if resolved_dispatch_id is not None:
        record['dispatch_id'] = resolved_dispatch_id
    if resolved_dispatch_packet is not None:
        record['dispatch_packet'] = resolved_dispatch_packet
    save(job_dir / 'job.json', record)
    return job_dir


def job_path(job):
    if Path(job).name != job or job in ('.', '..'):
        raise ValueError('Use a job ID, not a path')
    result = JOBS_ROOT / job / 'job.json'
    if not result.is_file():
        raise ValueError(f'Unknown job: {job}')
    return result


def advise(records):
    groups = collections.defaultdict(collections.Counter)
    for record in records:
        reviews = record.get('reviews', [])
        if reviews:
            review = reviews[-1]
            groups[(record['lane'], record['category'])][review['outcome']] += 1
    result = []
    for (lane, category), counts in sorted(groups.items()):
        failures = counts['reasoning_failure']
        advice = 'Continue with reviewer checks'
        if failures >= 2 or counts['scope_failure'] >= 1:
            advice = 'Escalate this category to Sonnet High or supervising Codex; Pro requires explicit selection'
        result.append(dict(lane=lane, category=category, outcomes=dict(counts), advice=advice))
    return result


def main(argv=None):
    cfg = config()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('run', 'start'):
        sub = commands.add_parser(action)
        sub.add_argument('--lane', choices=cfg['lanes'])
        sub.add_argument('--prompt-file', required=True)
        sub.add_argument('--workspace')
        sub.add_argument('--category', default='general')
        sub.add_argument('--timeout', type=float)
        sub.add_argument('--rounds', type=int, help='Codex resume rounds for this job (overrides the lane continue_rounds)')
    sub = commands.add_parser('note')
    sub.add_argument('job')
    sub.add_argument('--outcome', choices=OUTCOMES, required=True)
    sub.add_argument('--verification', required=True, help='Reviewer evidence: checks run and their results')
    sub.add_argument('--notes', default='')
    sub = commands.add_parser('status')
    sub.add_argument('job')
    commands.add_parser('report')
    commands.add_parser('doctor')
    sub = commands.add_parser('_execute', help=argparse.SUPPRESS)
    sub.add_argument('job')
    args = parser.parse_args(argv)
    if args.action in ('run', 'start'):
        directory = create_job(args, cfg)
        if args.action == 'run':
            record = execute(directory)
            print(json.dumps(record, indent=2))
            return 0 if record['status'] == 'completed' else 1
        flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS if os.name == 'nt' else 0
        runner = [sys.executable, str(Path(__file__).resolve()), '_execute', directory.name]
        with (directory / 'runner.log').open('ab') as log:
            try:
                # Break away from the launching shell's job object so the runner survives when that shell
                # (for example a coordinator's tool call) is torn down.
                proc = subprocess.Popen(runner, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                        creationflags=flags | (CREATE_BREAKAWAY_FROM_JOB if os.name == 'nt' else 0),
                                        start_new_session=os.name != 'nt')
            except OSError:
                proc = subprocess.Popen(runner, stdin=subprocess.DEVNULL, stdout=log, stderr=log, creationflags=flags,
                                        start_new_session=os.name != 'nt')
        print(json.dumps({'id': directory.name, 'runner_pid': proc.pid, 'status': 'queued'}))
    elif args.action == '_execute':
        execute(job_path(args.job).parent)
    elif args.action == 'status':
        print(job_path(args.job).read_text(encoding='utf-8'))
    elif args.action == 'note':
        path = job_path(args.job)
        record = json.loads(path.read_text(encoding='utf-8'))
        if record['status'] in ('queued', 'running'):
            raise ValueError('Wait until the worker finishes before recording review')
        if not args.verification.strip():
            raise ValueError('Verification evidence must not be empty')
        record['reviews'].append(dict(at=now(), outcome=args.outcome, verification=args.verification, notes=args.notes))
        save(path, record)
        print(json.dumps({'id': args.job, 'outcome': args.outcome}))
    elif args.action == 'report':
        records = [json.loads(p.read_text(encoding='utf-8')) for p in sorted(JOBS_ROOT.glob('*/job.json'))]
        print(json.dumps({'jobs': len(records), 'unreviewed': sum(not r.get('reviews') for r in records), 'cli_statuses': dict(collections.Counter(r['status'] for r in records)), 'categories': advise(records), 'results': [{'id': r['id'], 'lane': r['lane'], 'category': r['category'], 'status': r['status'], 'requested_model': r['requested_model'], 'resolved_models': r.get('resolved_models', []), 'worker_status': r.get('worker_status'), 'continuations': len(r.get('continuations', [])), 'latest_review': r.get('reviews', [])[-1] if r.get('reviews') else None} for r in records]}, indent=2))
    else:
        results = {}
        for provider in sorted({s['provider'] for s in cfg['lanes'].values()}):
            try:
                results[provider] = {'executable': executable(provider, cfg), 'available': True}
            except FileNotFoundError as exc:
                results[provider] = {'available': False, 'error': str(exc)}
        print(json.dumps({'workspace': cfg['default_workspace'], 'workspace_exists': Path(cfg['default_workspace']).is_dir(), 'providers': results, 'authentication': 'Not tested; doctor launches no paid jobs'}, indent=2))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(2)
