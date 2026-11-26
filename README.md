# Agent Manager

Agent Manager has two parts that work together:

- **Forth64**: a 64-bit Forth system (`forth/forth.exe`) with a small local-code **agent**. The agent asks a local language model to write a Forth word, checks the word in a fresh, isolated Forth process, retries with the diagnostics, and can learn the words that pass.
- **Manager (AM)**: a deterministic dispatcher (`manager/`, Python) that routes work packets to workers (local models, CLI coding agents), tracks quotas, writes a ledger and runs plan/run files.

Windows 10/11 x64 only. Nothing here bundles a model or a third-party tool; see [THIRD_PARTY.md](THIRD_PARTY.md).

## Quick start

Guided local LLM setup (checks hardware, recommends a model from `templates/models.catalog.json`, and configures Ollama):

```powershell
pwsh -File scripts\setup-fam.ps1 -DryRun      # inspect plan without downloading or installing
pwsh -File scripts\setup-fam.ps1              # interactive setup (or powershell -ExecutionPolicy Bypass -File scripts\setup-fam.ps1)
```

Forth64 + Ollama needs **no Python** (and `setup-fam.ps1` runs on stock Windows PowerShell 5.1 or PowerShell 7 with zero Python). Only Manager (`manager/`) and its pytest suite need Python 3.11+ — pass `-InstallPython` to `setup-fam.ps1` if you want it installed via `winget`.

Manual smoke checks:

```powershell
git clone https://github.com/ForthAgentManager/agent-manager.git
cd agent-manager\forth
'2 3 + .' | .\forth.exe          # prints: 5  ok
.\forth.exe agent agent_test < NUL    # last line: ALL FORTH AGENT TESTS PASSED
cd ..\manager
py -3.11 -B -m dispatch selftest      # first line: Selftest (...): OK
```

Full steps, with the check after each one, are in [INSTALL.md](INSTALL.md). Day-to-day use is in [USAGE.md](USAGE.md). An AI agent should start at [AGENTS.md](AGENTS.md).

## Layout

| Folder | What |
|---|---|
| `forth/` | `forth.exe`, the boot libraries, the agent (`agent*.f`), the sidecar scripts, mock sidecars and agent tests |
| `skills/` | an example skill registry and the skill tests (the live `manifest.f` sits in `forth/skills/`, next to the agent) |
| `manager/` | the dispatcher (`dispatch/`), `worker_hub.py`, default `config.json`, `lanes.json`, `hosts/`, tests, `bench/` |
| `scripts/` | prompt window, capability generator, and `check-public-tree.py` (leak gate) |
| `templates/` | copies of the default configs to start from |
| `schemas/` | JSON Schemas for the config, host, lanes, packet, plan, decision and ledger files |
| `docs/` | architecture, skill system, JSON formats, local models, building, troubleshooting, FAQ |

## Licence and the binary

MIT ([LICENSE](LICENSE)). `forth/forth.exe` is provided as is under the same licence. Its assembler source is not part of this repository, so the binary cannot be rebuilt from here; each release lists its SHA-256.
