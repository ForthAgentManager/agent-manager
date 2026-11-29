# Orchestration quick start: from a spec to a reviewed run

This is one real run, end to end. A **design** model turned a short spec into a run file, the run file was approved, Agent Manager ran it one step at a time on a **worker** lane, and the **orchestrator** (here Claude Opus, following [`orchestrator.md`](../manager/dispatch/prompts/orchestrator.md); it can just as well be you) reviewed each step and recorded the outcome. The output below is from that run, with paths shortened.

Every model call goes through a CLI you are already signed in to. Nothing here calls a paid API.

| Role | In this run | Through |
|---|---|---|
| Design | GPT Sol (`gpt-6.1-sol`, high effort, read-only sandbox) | `codex`, ChatGPT plan |
| Worker | GPT Terra (`gpt-6.1-terra`, high effort), lane `terra` | `codex`, ChatGPT plan |
| Orchestrator | Claude Opus, or you | the `dispatch run …` commands |

The clone, the project and Agent Manager's state sit side by side in one work folder: `<work>\agent-manager` (the clone), `<work>\tally`, `<work>\runs` and `<work>\am-state`. The commands use `$W` for that folder; set it once in the clone's `manager\` folder with `$W = (Resolve-Path ..\..).Path`.

You need Python 3.11 (`py -3.11`) with pytest, git, and the CLIs for the lanes you use: `codex` (`codex login`, ChatGPT) for Sol and Terra, `claude` for Opus, `agy` for Gemini Neon. All commands run from the `manager\` folder of your clone, in PowerShell.

## 1. Host profile

Agent Manager picks a host profile by `COMPUTERNAME`. Make one from the template:

```powershell
Copy-Item ..\templates\host.example.json hosts\mypc.json
```

Edit `hosts\mypc.json`: set `name` to `mypc`, `computer_names` to your `$env:COMPUTERNAME`, `state_root` to the full path of `<work>\am-state`, and `launchers` to `["hub"]` (add `"localscout"` or `"vibe"` only if you have them). Then:

```powershell
py -3.11 -B -m dispatch registry check
```

```
Registry OK: 19 lanes, 22 routes, 3 hosts validated.
```

## 2. A project with named checks

The project must be a git repository. This run used a tiny Python package, `tally` (`tally/core.py` with `count_words`, one test). Register it and give it the checks a run file may name:

```powershell
py -3.11 -B -m dispatch projects add $W\tally --name tally
py -3.11 -B -m dispatch projects add-check tally unit  --cmd "py -3.11 -m pytest -q" --timeout-s 120
py -3.11 -B -m dispatch projects add-check tally build --cmd "py -3.11 -m compileall -q tally" --timeout-s 60
py -3.11 -B -m dispatch projects list
```

```
Projects (<work>\am-state\.dispatch, enforce_registered=False): 1
  tally: git:main clean=True checks=['unit', 'build'] running=0 last=- (<work>\tally)
```

Quote `--cmd` as one string when the command has its own `-` options. A run file can only *name* these checks; it can never define a command.

## 3. Tell Agent Manager where your quota stands

Each subscription is a pool. Set what you know; routing skips a pool that is exhausted, and never sends Opus to an Anthropic pool whose state is `unknown`.

```powershell
py -3.11 -B -m dispatch pools set anthropic --pct-5h 95 --pct-week 36 --reset-in 3h6m   # from the Claude usage card
py -3.11 -B -m dispatch pools set google --state exhausted --reset-in 72h --note "Antigravity credits paused"
py -3.11 -B -m dispatch roles resolve design
```

```
Pool anthropic set to state=exhausted (source=manual_set)
Pool google set to state=exhausted (source=manual_set)
Role design on mypc: chosen=sol lane=planner.sol pool=chatgpt
  - neon-high [neon-high]: rejected (pool_exhausted)
  - opus [planner.opus]: rejected (anthropic_above_stop_pct)
  - sol [planner.sol]: chosen
```

The design role tries Gemini Neon, then Claude Opus, then GPT Sol (`roles` in `lanes.json`). To change the order on one machine, put an overlay in `lanes.user.json` beside `lanes.json`, for example `{"schema": "dispatch.lanes.user.v1", "roles": {"design": ["opus", "sol"]}}`. You do not need to set the ChatGPT pool by hand: after each Codex job Agent Manager reads the plan's own 5-hour and weekly usage from the Codex session log and updates the `chatgpt` pool. (This was added after the run below; in that run the pool stayed `unknown`.)

## 4. Design: spec to run file

The spec, `<work>\tally-cli.md`:

```markdown
# tally: line and character counts with a command line

`tally` (package `tally/`, tests in `tests/`, pytest) counts words today.

1. Add `count_lines(text)` and `count_chars(text)` to `tally/core.py`.
   Lines are counted like `wc -l` (number of newline characters); characters are `len(text)`.
   Add pytest tests for both in `tests/test_core.py`, including the empty string.
2. Add a command line: `python -m tally [--words|--lines|--chars] FILE` prints one integer
   (default `--words`) and exits 0; a missing file prints an error to stderr and exits 2.
   Put it in `tally/cli.py` with a `main(argv=None) -> int` and a `tally/__main__.py`,
   with tests in `tests/test_cli.py` that call `main()` on a temporary file.
3. Document the command line in `README.md` with one example per option.

Do not change `count_words`. No new dependencies.

Use the `terra` lane (GPT Terra, high effort) for every step.
```

```powershell
py -3.11 -B -m dispatch plan --runfile --project tally --name tally-cli --prompt-file $W\tally-cli.md --out-dir $W\runs
```

```
Spec: <work>\runs\tally-cli.md
Run file: <work>\runs\tally-cli.run.py
```

One Sol call, 39 seconds. The design prompt ([`design_runfile.md`](../manager/dispatch/prompts/design_runfile.md)) gets the project outline, the check *names* and the lane names, and Agent Manager refuses any reply whose run file fails `run check` (one repair round). The run file Sol wrote (step text shortened):

```python
'tally-cli'
PROJECT = '<work>\\tally'
BRANCH = 'feature/tally-line-char-cli'
RUNNER = 'terra'
CONTEXT_FILES = ['tally/core.py', 'tally/__init__.py', 'tests/test_core.py', 'README.md']
LIMITS = ["Change only the paths permitted by each step's scope.",
 'Do not change count_words or remove its existing tests.',
 'Do not add dependencies.',
 'Do not deploy or push.',
 'Make one commit per step and leave build and unit passing after each commit.']
STEPS = [{'id': 'counting', 'text': 'Add count_lines(text) as the number of newline characters and count_chars(text) as len(text). ...',
  'scope': ['tally/core.py', 'tests/test_core.py'], 'checks': ['build', 'unit'],
  'evidence': ['tally/core.py', 'tests/test_core.py'], 'new_tests': True, 'parallel': False},
 {'id': 'cli', 'text': 'Implement main(argv=None) -> int in tally/cli.py and the python -m tally entry point ...',
  'scope': ['tally/cli.py', 'tally/__main__.py', 'tests/test_cli.py'], 'checks': ['build', 'unit'],
  'evidence': ['tally/cli.py', 'tally/__main__.py', 'tests/test_cli.py'], 'new_tests': True,
  'after': ['counting'], 'parallel': False},
 {'id': 'documentation', 'text': 'Document CLI syntax, the default word-count mode, ... in README.md. ...',
  'scope': ['README.md'], 'checks': ['build', 'unit'], 'evidence': ['README.md'], 'new_tests': False,
  'after': ['cli'], 'parallel': False}]
NUDGES = 4
BUILD_CHECK = 'build'
SUITE_CHECK = 'unit'
raise SystemExit(am_run.main(__file__))
```

A run file is data: only these names, literal values and the fixed last line are allowed. `RUNNER` pins the worker lane for every step; without it each step is routed as implementation work (shape 11).

## 5. Check and approve

The orchestrator reads every step against the spec (are all spec items covered, are the checks strong enough?), then:

```powershell
py -3.11 -B -m dispatch run check   $W\runs\tally-cli.run.py
py -3.11 -B -m dispatch run approve $W\runs\tally-cli.run.py
```

```
Run file OK: <work>\runs\tally-cli.run.py
approve: tally-cli-e0fb5da4
```

Approval records the file's SHA-256. If the file changes afterwards, `run start` refuses it until it is approved again.

## 6. Start and watch

```powershell
py -3.11 -B -m dispatch run start  $W\runs\tally-cli.run.py
py -3.11 -B -m dispatch run status $W\runs\tally-cli.run.py
```

```
start: tally-cli-e0fb5da4
running: pid=22608 worktree=<work>\am-state\.dispatch\worktrees\am-tally-cli-e0fb5da4
```

The runner works in its own git worktree, never in your checkout. For each step it sends the step to the `RUNNER` lane, then checks that the worker made a new commit, changed only files inside the step's scope, left the evidence files tracked, passed `BUILD_CHECK`, the step's checks and `SUITE_CHECK`, and (for `new_tests`) raised the suite's passing count. If any of that fails it nudges the same worker session with the failure (up to `NUDGES` times). A broken build or suite halts the run. Read `run status` when you come back to it; there is no need to watch it.

```
finished: pid=22608 worktree=<work>\am-state\.dispatch\worktrees\am-tally-cli-e0fb5da4
  counting: finished nudges=0 minutes=0.859
  cli: finished nudges=0 minutes=1.272
  documentation: finished nudges=0 minutes=0.861
```

Three Terra calls, one per step, no nudges, about 3 minutes in all.

## 7. Review, record, report

A step is verified only after the orchestrator has reviewed its diff and recorded an outcome. `run report` gives each step's commit range:

```powershell
git -C $W\am-state\.dispatch\worktrees\am-tally-cli-e0fb5da4 show 3faeea4
py -3.11 -B -m dispatch note --run $W\runs\tally-cli.run.py --step counting --outcome pass --verification "count_lines/count_chars match the spec; count_words unchanged; build ok; pytest 14 passed"
py -3.11 -B -m dispatch note --run $W\runs\tally-cli.run.py --step cli --outcome pass --verification "default --words, exclusive options, missing file -> stderr + exit 2; pytest 14 passed"
py -3.11 -B -m dispatch note --run $W\runs\tally-cli.run.py --step documentation --outcome pass --verification "README: syntax, default, one example per option, missing-file behaviour"
py -3.11 -B -m dispatch run report $W\runs\tally-cli.run.py
```

```
finished: 3/3 finished, 0 unverified
  counting: finished nudges=0 minutes=0.859 review=3faeea4^..3faeea4 lane=terra model=gpt-6.1-terra outcome=pass
  cli: finished nudges=0 minutes=1.272 review=7e08b4e^..7e08b4e lane=terra model=gpt-6.1-terra outcome=pass
  documentation: finished nudges=0 minutes=0.861 review=8b116d7^..8b116d7 lane=terra model=gpt-6.1-terra outcome=pass
```

The work is on branch `dispatch/am-tally-cli-e0fb5da4` in the run's worktree; merge it into your project when you are satisfied. Outcomes other than `pass` are `reasoning_failure`, `scope_failure`, `handback`, `infrastructure_failure` and `quota`.

If a step gives up, read its `problem` in `run status --json`, then rewrite the step narrower and restart with `run start --from <step>`, or move it to a stronger lane. If the run halts, repair or revert the build first.

## What was recorded

`<state_root>\.dispatch\ledger.jsonl` has one line per attempt event. For this run: one `planner` event (lane `planner.sol`, model `gpt-6.1-sol`, 39 s, 31,493 tokens in, 1,665 out) and, for each step, `routed`, `launched` and `finished` events (lane `terra`, pool `chatgpt`, seconds, tokens, hub job and scope check; `finished` events now also carry the plan's usage windows). `py -3.11 -B -m dispatch report` summarises the ledger per lane and work shape. The per-step runner records are in `<work>\runs\tally-cli.run.jsonl`, and the outcomes you noted are in `<state_root>\.dispatch\runs\<run key>\outcomes.jsonl`.

## Automatic review tiers

Run-file steps are reviewed by the orchestrator, as above. A job sent with `dispatch submit` is reviewed automatically when its diff changes more than 30 lines (or the packet sets `"auto_review": true`). The review goes to one of two tiers, set in the `auto_review` block of `lanes.json`:

| Tier | When | Lanes, in order |
|---|---|---|
| big | the diff changes **400 or more lines**, or the job is shape 9 (security, privacy, concurrency, state ordering) | `neon-high` (Gemini Neon), `opus-xhigh` (Claude Opus, extra-high effort) |
| standard | everything else | `opus-high` (Claude Opus, high effort), `sol-high` (GPT Sol, high effort) |

A reviewer never comes from the implementer's model family: a Claude worker's standard review goes to Sol, not Opus. If no lane in the tier is usable, the review is handed back to the coordinator. Change the thresholds or lanes in `lanes.json`:

```json
"auto_review": {
  "min_diff_lines": 30,
  "big": {"min_diff_lines": 400, "shapes": [9], "lanes": ["neon-high", "opus-xhigh", "coordinator"]},
  "standard": {"lanes": ["opus-high", "sol-high", "coordinator"]}
}
```

## Notes from the run

- A ChatGPT Codex login listed `gpt-6.2-sol` but `codex exec` refused it (`model_not_in_accessible_catalog`), so the Sol design lane uses `gpt-6.1-sol`. The refused requests failed in about 3 seconds and ran no model turn; the ledger records them as `infrastructure_failure` with the reason.
- The design call runs `codex exec` with a read-only sandbox: the designer can read the project but cannot change it.
