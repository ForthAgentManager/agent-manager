"""Fixed, injectable runner for Agent Manager run files."""
from __future__ import annotations

import argparse
import ast
import json
import re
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
    names = {"PROJECT", "BRANCH", "CONTEXT_FILES", "LIMITS", "STEPS", "NUDGES", "CHECKS", "BUILD_CHECK", "SUITE_CHECK"}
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


def run(path, runner, *, first_step=None, command_runner=None, checks=None, clock=time.monotonic, workspace=None):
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

    def record(step_id, status, nudges, started, start, problem):
        commits = []
        if start:
            code, output = git("rev-list", "--reverse", f"{start}..HEAD")
            if not code:
                commits = output.splitlines()
        item = {"step": step_id, "ok": status == "finished", "status": status,
                "nudges": nudges, "minutes": round((clock() - started) / 60, 3),
                "commits": commits, "lane": getattr(runner, "lane", None),
                "model": getattr(runner, "model", None), "problem": problem}
        with json_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(item) + "\n")
        log(f"{step_id}: {status}; {problem or 'ok'}")

    def verify(step, start, baseline):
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
            session, _ = runner.start(prompt)
            problem, broken = verify(step, start, baseline)
            while problem and nudges < nudges_limit:
                runner.resume(session, problem + "\n\n" + NORTON_RULE)
                nudges += 1
                problem, broken = verify(step, start, baseline)
        except QuotaExceeded as exc:
            record(sid, "quota", nudges, started, start, str(exc) or "Lane quota reached")
            return 2
        status = "finished" if not problem else ("halted" if broken else "gave_up")
        record(sid, status, nudges, started, start, problem or None)
        outcomes[sid] = not problem
        if status == "halted":
            return 1
    return 0


def main(path, first_step=None, runner=None, workspace=None):
    if runner is None:
        print("The real runner is not wired yet.")
        return 5
    return run(path, runner, first_step=first_step, workspace=workspace)


def _cli():
    parser = argparse.ArgumentParser(description="Run an Agent Manager run file")
    parser.add_argument("file")
    parser.add_argument("--from", dest="first_step")
    parser.add_argument("--workspace")
    args = parser.parse_args()
    return main(args.file, first_step=args.first_step, workspace=args.workspace)


if __name__ == "__main__":
    raise SystemExit(_cli())
