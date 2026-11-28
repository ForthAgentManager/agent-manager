"""Fixed, injectable runner for Agent Manager run files."""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path

NORTON_RULE = "Norton scans every new or rebuilt .exe for about 60 seconds on its first launch. After any build that produces an .exe, run it once and wait for that launch to finish before relaunching the app or timing anything. Use ready timeouts of at least 120 seconds. A first launch that seems hung for a minute is the scan, not a failure: do not kill it, rebuild, or report a bug."
RUNNER_RULES = (
    "You are not done until the code is written, the step's checks pass, and everything is committed. "
    "Use the commit message form 'AM <step id>: <what>'. Do not stop to summarize, ask questions, or make proposals. "
    "Never start other workers. Edit only inside the step's scope. " + NORTON_RULE
)


class QuotaExceeded(Exception):
    """The runner's lane has exhausted its quota."""


def load_run_file(path):
    names = {"PROJECT", "BRANCH", "CONTEXT_FILES", "LIMITS", "STEPS", "NUDGES", "CHECKS", "BUILD_CHECK", "SUITE_CHECK", "RUNNER"}
    try:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeError) as exc:
        raise ValueError(f"Cannot read run file: {exc}") from exc
    data = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in names:
                    try:
                        data[target.id] = ast.literal_eval(node.value)
                    except (ValueError, TypeError, SyntaxError) as exc:
                        raise ValueError(f"{target.id} must be literal") from exc
    for required in ("PROJECT", "STEPS"):
        if required not in data:
            raise ValueError(f"Missing {required}")
    return data


def _command(argv, cwd, timeout):
    try:
        result = subprocess.run(argv, cwd=cwd, timeout=timeout, capture_output=True,
                                text=True, errors="replace")
        return result.returncode, (result.stdout or "") + (result.stderr or "")
    except subprocess.TimeoutExpired as exc:
        def text(value):
            return value.decode(errors="replace") if isinstance(value, bytes) else (value or "")
        return 124, text(exc.stdout) + text(exc.stderr) + "\nCommand timed out"
    except OSError as exc:
        return 127, str(exc)


def _count(output):
    matches = re.findall(r"(\d+) passed\b", output)
    return int(matches[-1]) if matches else None


WARMUP_TIMEOUT_S = 120


def _warmup(exe_path, timeout_s):
    try:
        proc = subprocess.Popen([exe_path], cwd=str(Path(exe_path).parent),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=os.name != 'nt')
        try:
            return proc.wait(timeout=max(timeout_s, WARMUP_TIMEOUT_S)), ''
        except subprocess.TimeoutExpired:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                               capture_output=True, check=False)
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.wait()
            return None, 'still running after warm-up; stopped'
    except OSError as exc:
        return 127, str(exc)


def _exe_snapshot(root):
    root = Path(root)
    result = {}
    for directory, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if name not in {'.git', 'node_modules', '.venv', '__pycache__'}]
        for name in files:
            if name.lower().endswith('.exe'):
                path = Path(directory) / name
                try:
                    stat = path.stat()
                    result[path.relative_to(root).as_posix()] = (stat.st_mtime_ns, stat.st_size)
                except OSError:
                    continue
    return result


def run(path, runner, *, first_step=None, command_runner=None, checks=None, clock=time.monotonic, workspace=None, warmup=None):
    command = command_runner or _command
    try:
        data = load_run_file(path)
        project = str(workspace if workspace is not None else data["PROJECT"])
        steps = data["STEPS"]
        if not isinstance(data["PROJECT"], str) or not isinstance(steps, list):
            raise ValueError("PROJECT must be a string and STEPS must be a list")
        ids = [step["id"] for step in steps]
        if first_step is not None and first_step not in ids:
            raise ValueError(f"Unknown first step: {first_step}")
        selected = steps[ids.index(first_step):] if first_step is not None else steps
        table = checks if checks is not None else data.get("CHECKS", {})
        nudges_limit = data.get("NUDGES", 4)
        if not isinstance(nudges_limit, int) or isinstance(nudges_limit, bool) or nudges_limit < 0:
            raise ValueError("NUDGES must be a nonnegative integer")
        if not isinstance(table, dict):
            raise ValueError("CHECKS must be a dictionary")
        for step in selected:
            for key in ("id", "text", "scope", "checks", "evidence"):
                if key not in step:
                    raise ValueError(f"Step missing {key}")
            for name in step["checks"] + [n for n in (data.get("BUILD_CHECK"), data.get("SUITE_CHECK")) if n]:
                if name not in table:
                    raise ValueError(f"Unknown check: {name}")
            if step.get("new_tests") and not data.get("SUITE_CHECK"):
                raise ValueError("new_tests requires SUITE_CHECK")
        if data.get("SUITE_CHECK") and data["SUITE_CHECK"] not in table:
            raise ValueError(f"Unknown check: {data['SUITE_CHECK']}")
        code, output = command(["git", "rev-parse", "--verify", "HEAD"], project, None)
        if code:
            raise ValueError(f"Cannot read project HEAD: {output}")
    except (ValueError, TypeError, KeyError, IndexError, OSError) as exc:
        print(f"Run setup error: {exc}")
        return 5

    run_path = Path(path)
    stem = run_path.with_suffix("")
    json_path = stem.with_suffix(stem.suffix + ".jsonl")
    log_path = stem.with_suffix(stem.suffix + ".log")
    outcomes = {}
    warmed_versions = {}

    def log(message):
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(f"{datetime.now().isoformat(timespec='seconds')} {message}\n")

    def git(*args):
        return command(["git", *args], project, None)

    def check(name):
        entry = table[name]
        try:
            return command(list(entry["argv"]), str(Path(project) / entry.get("cwd", ".")), entry.get("timeout_s", 1800))
        except (KeyError, TypeError, OSError) as exc:
            return 1, f"Invalid check {name}: {exc}"

    def record(step_id, status, nudges, started, start, problem, warmed=None):
        commits = []
        if start:
            code, output = git("rev-list", "--reverse", f"{start}..HEAD")
            if not code:
                commits = output.splitlines()
        item = {"step": step_id, "ok": status == "finished", "status": status,
                "nudges": nudges, "minutes": round((clock() - started) / 60, 3),
                "commits": commits, "lane": getattr(runner, "lane", None),
                "model": getattr(runner, "model", None), "problem": problem,
                "warmed": list(warmed or [])}
        with json_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(item) + "\n")
        log(f"{step_id}: {status}; {problem or 'ok'}")

    def verify(step, start, baseline, before, step_warmed):
        problems = []
        broken = False
        code, head = git("rev-parse", "--verify", "HEAD")
        if code:
            problems.append(f"Cannot read HEAD: {head}")
        elif head.strip() == start:
            problems.append("no new commit for this step")
        code, output = git("status", "--porcelain", "--untracked-files=no")
        if code:
            problems.append(f"Cannot inspect tracked changes: {output}")
        elif output.strip():
            problems.append("uncommitted tracked changes:\n" + output.strip())
        code, output = git("diff", "--name-only", "-z", start, "HEAD")
        if code:
            problems.append(f"Cannot inspect changed files: {output}")
        else:
            for changed in filter(None, output.split("\0")):
                if not any(changed.startswith(prefix) for prefix in step["scope"]):
                    problems.append(f"out-of-scope change: {changed}")
        for evidence in step["evidence"]:
            code, output = git("ls-files", "--error-unmatch", "--", evidence)
            if code:
                problems.append(f"missing tracked evidence: {evidence}\n{output}")
        names = []
        for name in [data.get("BUILD_CHECK"), *step["checks"], data.get("SUITE_CHECK")]:
            if name and name not in names:
                names.append(name)
        results = {}
        for name in names:
            code, output = check(name)
            results[name] = (code, output)
            if name == data.get("BUILD_CHECK") and not code:
                now = _exe_snapshot(project)
                for rel in sorted(now):
                    if now[rel] != before.get(rel) and warmed_versions.get(rel) != now[rel]:
                        warm_code, text = (warmup or _warmup)(str(Path(project) / rel), WARMUP_TIMEOUT_S)
                        log(f"warmup {rel}: {'timeout' if warm_code is None else warm_code} {(text or '').splitlines()[0] if text else ''}".rstrip())
                        warmed_versions[rel] = now[rel]
                        if rel not in step_warmed:
                            step_warmed.append(rel)
            if code:
                problems.append(f"check {name} failed (exit {code}):\n{output}")
                if name in (data.get("BUILD_CHECK"), data.get("SUITE_CHECK")):
                    broken = True
        if step.get("new_tests"):
            suite = data["SUITE_CHECK"]
            count = _count(results[suite][1])
            if baseline is None or count is None or count <= baseline:
                problems.append(f"suite passing count did not rise: before={baseline}, after={count}")
        return "\n\n".join(problems), broken

    for step in selected:
        sid = step["id"]
        started = clock()
        failed_dependencies = [dep for dep in step.get("after", []) if dep in outcomes and not outcomes[dep]]
        if failed_dependencies:
            problem = "failed dependencies: " + ", ".join(failed_dependencies)
            record(sid, "skipped", 0, started, None, problem)
            outcomes[sid] = False
            continue
        code, output = git("rev-parse", "--verify", "HEAD")
        if code:
            print(f"Cannot read HEAD: {output}")
            return 5
        start = output.strip()
        before = _exe_snapshot(project)
        step_warmed = []
        baseline = None
        if step.get("new_tests"):
            code, output = check(data["SUITE_CHECK"])
            if not code:
                baseline = _count(output)
        prompt = (RUNNER_RULES + "\n\n" +
                  f"Project: {project}\nBranch: {data.get('BRANCH', '')}\n"
                  f"Scope: {step['scope']}\nChecks: {step['checks']}\nEvidence: {step['evidence']}\n"
                  f"Context files: {data.get('CONTEXT_FILES', [])}\nLimits: {data.get('LIMITS', [])}\n"
                  f"Step {sid}: {step['text']}")
        nudges = 0
        try:
            if getattr(runner, 'wants_step', False):
                session, _ = runner.start(prompt, step=step)
            else:
                session, _ = runner.start(prompt)
            problem, broken = verify(step, start, baseline, before, step_warmed)
            while problem and nudges < nudges_limit:
                runner.resume(session, problem + "\n\n" + NORTON_RULE)
                nudges += 1
                problem, broken = verify(step, start, baseline, before, step_warmed)
        except QuotaExceeded as exc:
            record(sid, "quota", nudges, started, start, str(exc) or "Lane quota reached", step_warmed)
            return 2
        status = "finished" if not problem else ("halted" if broken else "gave_up")
        record(sid, status, nudges, started, start, problem or None, step_warmed)
        outcomes[sid] = not problem
        if status == "halted":
            return 1
    return 0


def main(path, first_step=None, runner=None, workspace=None, state_dir=None, checks_dir=None, warmup=None,
         engine_kwargs=None):
    from .engine import check_recursion_guard, RecursionGuardError
    try:
        check_recursion_guard()
    except RecursionGuardError:
        print('A runner started by a worker cannot dispatch.')
        return 5
    if state_dir is None:
        print('No state dir: start runs with dispatch run start.')
        return 5
    from .projects import load_projects_registry, _norm_path_key, _load_project_checks
    from .route import DEFAULT_CHECKS_DIR
    try:
        data = load_run_file(path)
        registry = load_projects_registry(Path(state_dir))
        entry = next((p for p in registry.get('projects', ())
                      if _norm_path_key(p['path']) == _norm_path_key(data['PROJECT'])), None)
        if entry is None:
            print(f"Project is not registered: {data['PROJECT']}")
            return 5
        table = _load_project_checks(entry, Path(checks_dir) if checks_dir else DEFAULT_CHECKS_DIR)
    except (ValueError, TypeError, KeyError, OSError) as exc:
        print(f'Run setup error: {exc}')
        return 5
    if runner is None:
        from .am_runner import DispatchRunner
        name = Path(path).name
        run_name = name[:-7] if name.endswith('.run.py') else Path(path).stem
        runner = DispatchRunner(run_name=run_name, workspace=workspace or data['PROJECT'],
                                state_dir=state_dir, checks_dir=checks_dir,
                                engine_kwargs=engine_kwargs, route=data.get('RUNNER'))
    return run(path, runner, first_step=first_step, checks=table, workspace=workspace, warmup=warmup)


def _cli():
    parser = argparse.ArgumentParser(description="Run an Agent Manager run file")
    parser.add_argument("file")
    parser.add_argument("--from", dest="first_step")
    parser.add_argument("--workspace")
    parser.add_argument("--state-dir")
    parser.add_argument("--checks-dir")
    # The caller's runtime configuration, so step packets route with the same
    # lanes, hub config and host as the dispatch command that started the run.
    parser.add_argument("--host")
    parser.add_argument("--lanes")
    parser.add_argument("--hub-config")
    parser.add_argument("--hosts-dir")
    parser.add_argument("--user-lanes")
    args = parser.parse_args()
    return main(args.file, first_step=args.first_step, workspace=args.workspace,
                state_dir=args.state_dir, checks_dir=args.checks_dir,
                engine_kwargs=engine_kwargs_from_args(args))


ENGINE_ARGS = (("host", "host_override"), ("lanes", "lanes_path"), ("hub_config", "hub_config_path"),
               ("hosts_dir", "hosts_dir"), ("user_lanes", "user_lanes_path"))


def engine_kwargs_from_args(args):
    """Map am_run's runtime options to submit_packet/resubmit_packet keyword arguments."""
    kwargs = {}
    for attr, key in ENGINE_ARGS:
        value = getattr(args, attr, None)
        if value:
            kwargs[key] = value if attr == "host" else Path(value)
    return kwargs


if __name__ == "__main__":
    raise SystemExit(_cli())
