# Agent Manager

Run a team of AI models from the subscriptions you already have. A powerhouse model designs the work, an orchestrator runs it step by step, and worker models do the steps. Agent Manager is the deterministic part in the middle: it routes each job, tracks quotas, runs the checks and keeps the record.

Bring your own accounts: Claude Code, Codex (ChatGPT plan), Antigravity (Gemini), Vibe, or a local model through Ollama. Nothing here bundles a model or calls a paid API on its own. Windows 10/11 x64.

## How it works

```
 you ── request ──> DESIGN model ── spec + run file ──> you approve it
                                                            │
                          ORCHESTRATOR ── one step at a time ──> WORKER lane
                               ▲                                     │
                               └──── named checks · ledger · quota pools ────┘
```

| Role | What it does | Examples |
|---|---|---|
| **Design** | Turns your request into a spec and a run file: ordered steps, each with one write scope and the names of the checks that prove it is done. Prompt: [`design_runfile.md`](manager/dispatch/prompts/design_runfile.md) | Gemini Neon, Claude Opus, GPT Sol |
| **Orchestrate** | Runs an approved run file. It hands each step to a worker, runs that step's checks, nudges the same worker session when a check fails (4 times by default), and halts if the build or suite breaks | Claude Opus, Claude Sonnet |
| **Run** | Does one step inside the project, within that step's scope | GPT Terra, Gemini Hydrogen, Claude Sonnet, a local model |
| **Review** | Gives a second opinion on a diff from another model family | GPT Sol, Claude Opus, Gemini Neon |

What the Manager (`manager/`, Python) adds:

- **Routing.** A packet goes to a lane by the shape of the work (22 routes), the host and recorded history. Roles are configurable: `dispatch roles show` lists which lane fills each one.
- **Quota pools.** Each subscription is a pool (Anthropic, ChatGPT, Google, Mistral, local). A pool that hits its limit is skipped until it resets, so routing picks the next suitable lane instead of stopping.
- **Checks a model can't rewrite.** Run files only *name* checks. The commands live in your project's check table, and a run file is approved by its SHA-256, so an edited file must be approved again.
- **A ledger.** Every attempt, outcome, nudge and quota stop is recorded, so you can see which model is reliable for which kind of work.

Status: post-v0.1.0 development. Routing, pools, the ledger and run-file checking are covered by the test suite. The full design → run file → orchestrated run loop is new; expect rough edges. The Forth smoke and mock suites, dispatcher self-test, registry checks, Manager tests, and a synthetic offline CPU adapter run have passed on the development machine. The 7B recipe has not been tested.

## Quick start

```powershell
git clone https://github.com/ForthAgentManager/agent-manager.git    # or download the zip and unzip it
cd agent-manager
powershell -ExecutionPolicy Bypass -File .\install.ps1 -DryRun     # what it would do, as JSON; changes nothing
powershell -ExecutionPolicy Bypass -File .\install.ps1             # set up this machine
cd manager
py -3.11 -B -m dispatch registry show    # your lanes and the pool each one draws on
py -3.11 -B -m dispatch roles show       # which lane is design, coordinator, reviewer ...
py -3.11 -B -m dispatch route --packet ..\templates\packet.example.json --dry-run
```

`install.ps1` checks Python 3.11+ and git (offering `winget` installs, only after you confirm), finds the Claude Code, Codex, Antigravity and Vibe CLIs and asks each whether it is signed in (it never reads a token), writes this computer's host profile and `manager\config.json`, pauses lanes whose CLI is missing, can set up a local model, and finishes with `selftest`, `registry check` and `roles show`. It is safe to re-run and never writes keys; `-Yes` accepts the defaults. The last command above shows where a sample job would go without running anything. Run files: `dispatch plan --runfile` asks the design role for a spec and run file, and `dispatch run check | approve | start | status | stop` checks and runs one; [docs/orchestration-quickstart.md](docs/orchestration-quickstart.md) walks through a real run end to end. Full steps, with the check after each one, are in [INSTALL.md](INSTALL.md); day-to-day use is in [USAGE.md](USAGE.md). An AI agent should start at [AGENTS.md](AGENTS.md).

## Also included: Forth64 and a local-model agent

`forth/forth.exe` is a small 64-bit Forth system with a local-code agent that asks a local model for a word and validates it in a fresh process. Its learning workflow can persist validated skills and update the Forth manifest. Run it with `forth.exe agent`; it needs no Python. `scripts\setup-fam.ps1` checks your hardware, recommends a local model and sets up Ollama (`-DryRun` shows the plan first). See [USAGE.md](USAGE.md) sections 1–3.

The Manager also has an offline [code index](USAGE.md#4-manager-manager), and the optional [training tool](training/README.md) trains a LoRA adapter using a model you supply. The 7B training path has not been measured.

## Layout

| Folder | What |
|---|---|
| `manager/` | the dispatcher (`dispatch/`: routing, roles, pools, ledger, run files, prompts), `worker_hub.py`, default `config.json`, `lanes.json`, `hosts/`, tests, `bench/` |
| `templates/` | copies of the default configs to start from |
| `schemas/` | JSON Schemas for the config, host, lanes, packet, plan, decision and ledger files |
| `forth/` | `forth.exe`, its boot libraries, the local-code agent (`agent*.f`), sidecar scripts and agent tests |
| `skills/` | an example skill registry and the skill tests |
| `scripts/` | local-model setup, capability generator, and `check-public-tree.py` (leak gate) |
| `training/` | optional local LoRA training, independent dependencies and licensed Forth exercises |
| `docs/` | architecture, JSON formats, local models, skill system, building, troubleshooting, FAQ |

## Licence and the binary

MIT ([LICENSE](LICENSE)). `forth/forth.exe` is provided as is under the same licence. Its assembler source is not part of this repository, so the binary cannot be rebuilt from here; each release lists its SHA-256.
