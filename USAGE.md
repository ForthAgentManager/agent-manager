# Using Agent Manager

All commands run from the folder named in each heading. Checks marked **verified** are exercised by the committed tests; checks marked **needs a model** are not (no model ships here).

## 1. Forth64 (`forth\`)

```powershell
'2 3 + .' | .\forth.exe
```

Expected: `5  ok`. Run `.\forth.exe` alone for an interactive prompt. `boot.f` loads next to the exe, so always start it from its own folder or by full path.

## 2. The agent with a real model (`forth\`, needs a model)

Set up a model first ([docs/local-models.md](docs/local-models.md)), then start the agent session and give it a task:

```powershell
$env:LLAMA_SERVER_URL = 'http://localhost:11434'      # Ollama, for example
$env:LLAMA_SERVER_MODEL = 'qwen2.5-coder:7b'           # any coder model you have pulled
.\forth.exe agent
```

At the Forth prompt:

```forth
s" write a word that computes fibonacci" agent
```

What happens: the agent writes `agent_prompt.txt`, calls `agent_sidecar.cmd`, reads `agent_reply.txt`, extracts the Forth code, loads it in a fresh `forth.exe` and checks it, and feeds diagnostics into up to `agent-max-rounds` retries (`<n> agent-max-rounds !`). A candidate that passes is loaded into your session. Mock mode, used by the tests and needing no model: `agent-use-mock`.

Files appear in the current folder (`agent_prompt.txt`, `agent_reply.txt`, `agent_stderr.txt`, `agent_candidate.f`, `agent_check.txt`); they are git-ignored.

## 3. Skills

A skill is a passing, tested word the agent kept. Learned skills are recorded beside `forth\skills\manifest.f`, which is a generated list of includes (empty on a fresh install). See [docs/skill-system.md](docs/skill-system.md).

## 4. Manager (`manager\`)

Verify the install (**verified**):

```powershell
py -3.11 -B -m dispatch selftest
py -3.11 -B -m dispatch registry check
```

Expected: `Selftest (...): OK` and `Registry OK: 15 lanes, 22 routes, 2 hosts validated.`

The dispatcher picks a host profile by your `COMPUTERNAME`. A machine that matches none fails with `Cannot match COMPUTERNAME=...`. Either pass the shipped example profile, or add your own:

```powershell
py -3.11 -B -m dispatch --host hosta registry show
Copy-Item ..\templates\host.example.json hosts\mypc.json   # then edit name, computer_names, state_root, hub_root
```

Expected for the first command: `Host: hosta (...)` followed by one line per lane. The shipped host profiles use `state_root` `.`, so the dispatcher keeps its state in `.dispatch` under the folder you run it from (set an absolute `state_root` to move it). Every external-provider lane (Claude, Codex, Antigravity, Mistral) needs that provider's own CLI or key; nothing is enabled for you. To add a key: `py -3.11 -B -m dispatch keys --help` (stored encrypted for your Windows user, never in a file here).

Route a work packet without running anything (`templates\packet.example.json` is a minimal packet; its `brief_file` and `workspace` are relative to where you run the command; see [docs/json-formats.md](docs/json-formats.md)):

```powershell
py -3.11 -B -m dispatch --host hosta route --packet ..\templates\packet.example.json --dry-run --json
```

For deterministic source navigation, use `py -3.11 -B -m dispatch index build --workspace ..`, then `index find NAME`, `index refs NAME`, or `index summary` with the same `--workspace`. Each command refreshes tracked Python and Forth files, including local edits; it does not index untracked files. Results contain relative paths and lines. Forth reference resolution is lexical, so a reference with `resolved: false` may be a runtime primitive or dynamically defined word. The workspace-specific SQLite database is under `manager/.dispatch/indexes` by default; pass `--state-dir` to place it under a different dispatcher state directory. Parse errors appear in `index status`.

Run files (a reviewed list of steps a design model writes and runner models carry out): the whole loop, from a spec to a reviewed run, is in [docs/orchestration-quickstart.md](docs/orchestration-quickstart.md). The files in `manager\tests\fixtures\runfiles\` are test inputs with a `__PROJECT__` placeholder, not runnable examples.

`manager\worker_hub.py` is the older direct launcher for CLI workers: `py -3.11 -B manager\worker_hub.py doctor` (see `manager\README.md`).

## 5. Migrating older configurations

Remove `localscout` from old host `launchers` and remove `localscout_root`. Remove LocalScout lanes and their route entries from custom lane configurations. A legacy LocalScout route now hands back with a migration message instead of activating a fallback. Use `forth.exe agent` for the local Forth workflow, or explicitly configure an enabled Manager lane. Historical LocalScout ledger imports remain readable.
