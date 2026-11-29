# Install

Every step has one command and an **Expected** line you can check. PowerShell 7 (`pwsh`) is assumed; `cmd` works for the Forth commands too.

## Prerequisites

| Need | Version | Where from | Needed for |
|---|---|---|---|
| Windows 10/11 x64 | any current | | everything |
| Python | 3.11 or newer (`py -3.11`) | python.org | Manager, tests only (not needed for Forth64 + Ollama or `setup-fam.ps1`) |
| Git | any | git-scm.com | clone path only |
| pytest | any (`py -3.11 -m pip install pytest`) | PyPI | the Manager test suite only |
| A local model runtime | see [docs/local-models.md](docs/local-models.md) | Ollama (ollama.com) or llama.cpp (github.com/ggml-org/llama.cpp) | real agent jobs only; not needed for the smoke tests |

The mock tests need no model, no network and no compiler.

## One-step install

From the folder you downloaded or cloned:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -DryRun
```

Expected: JSON with `"dry_run": true`, the Python version it found, the CLIs it found and whether each is signed in, the planned actions (for example `Create host profile <computer>.json` and `Fill config.json`), and `selftest` and `registry_check` with `exit_code` 0. Nothing is installed or written.

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

Expected: one line per CLI (`found (sign-in: signed_in)`, `missing` ...), the actions it took, the `selftest`, `registry check` and `roles show` output, and a short **Next** list. It asks for your default workspace (the folder your projects are in) and asks before installing anything with `winget`, replacing an existing host profile for this computer, or updating a `config.json` you have customised. Run it again at any time: it keeps what is there, pauses lanes whose CLI is still missing (reason `no_cli`) and clears those pauses once the CLI is found.

| Switch | Effect |
|---|---|
| `-DryRun` | print the plan as JSON; install and write nothing |
| `-Yes` | accept the defaults (winget installs, default workspace); never replaces an existing profile or customised config and never sets up a local model |
| `-Workspace <folder>` | default workspace, instead of asking |
| `-StateRoot <folder>` | where the ledger, pools and runs are kept (default `.\state`) |
| `-Force` | replace this computer's host profile and update a customised config without asking |
| `-LocalModels`, `-SkipLocalModels` | run, or do not offer, `scripts\setup-fam.ps1` |

The host profile (`manager\hosts\<computer>.json`), `manager\config.json` and `state\` then hold this machine's paths: do not commit them to a public fork (the leak gate, `scripts\check-public-tree.py`, flags absolute paths). Generated host profiles and `state\` are git-ignored.

The numbered steps below do the same by hand and add the smoke tests.

## Guided setup (optional)

Use `scripts\setup-fam.ps1` to probe GPU VRAM / RAM / disk space, pick a model from `templates\models.catalog.json`, optionally install prerequisites via `winget`, and write `forth-agent.local.json`:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-fam.ps1 -DryRun
pwsh -File scripts\setup-fam.ps1
```

- **Forth64 + Ollama needs no Python** (`setup-fam.ps1` runs on stock Windows PowerShell 5.1 or PowerShell 7).
- **Manager (`manager/`) needs Python 3.11+** — add `-InstallPython` (and `-InstallOllama`) if you want `setup-fam.ps1` to install them with `winget` after confirmation.

## 1. Get the files

Path A, download: take the release zip, check its SHA-256 against the value on the release page, and unzip anywhere.

```powershell
Get-FileHash .\agent-manager-v0.1.0.zip -Algorithm SHA256
```

Expected: the hash equals the one published with the release.

Path B, clone:

```powershell
git clone https://github.com/ForthAgentManager/agent-manager.git
```

Expected: an `agent-manager` folder containing `forth\forth.exe`.

## 2. Smoke test: Forth

```powershell
cd agent-manager\forth
'2 3 + .' | .\forth.exe
```

Expected: the output ends with `5  ok`. A new `.exe` can take about a minute on first launch while antivirus scans it (see [docs/troubleshooting.md](docs/troubleshooting.md)).

## 3. Smoke test: the agent without a model

```powershell
cmd /c ".\forth.exe agent agent_test < NUL"
```

Expected: the last line is `ALL FORTH AGENT TESTS PASSED`. Lines such as `ASSERTION FAILED ... 9 <> 999` before it are deliberate negative tests.

```powershell
cmd /c ".\forth.exe agent agent_learn_test < NUL"
```

Expected: the last line is `ALL AGENT LEARNING TESTS PASSED`.

## 4. Smoke test: Manager

```powershell
cd ..\manager
py -3.11 -B -m dispatch selftest
```

Expected: the first line ends with `: OK` and three `[PASS]` lines follow. The `agents_scan` line lists whichever supported CLIs (agy, claude, codex, vibe) are on your PATH; an empty list is fine.

```powershell
py -3.11 -B -m pytest -q -p no:cacheprovider tests test_worker_hub.py
```

Expected: `234 passed` (takes about 80 seconds).

## 5. Per-machine settings

Copy nothing yet: the defaults run in "standalone" mode. To customise, see [USAGE.md](USAGE.md) section 4. Environment variables the code reads:

| Variable | Meaning |
|---|---|
| `LLAMA_SERVER_URL` | base URL of an OpenAI-compatible server (for example Ollama at `http://localhost:11434`); switches the sidecar to server mode |
| `LLAMA_SERVER_MODEL` | model tag sent to that server |
| `LLAMA_CLI`, `LLAMA_MODEL`, `LLAMA_ARGS` | llama.cpp `llama-cli` path, GGUF path and arguments (CLI mode) |
| `FORTH_AGENT_JOBS_ROOT` | where hub job folders go (default `.worker-hub\jobs` in the repository root) |
| `FORTH_AGENT_LOCALSCOUT_ROOT`, `FORTH_AGENT_VIBE_ROOT` | optional external tool checkouts; not included here |
| `FORTH_AGENT_PYTHON` | Python used by `scripts\forth-prompt.ps1` |
| `SUBAGENT_MONITOR_REPO_DIR` | optional external monitor checkout |

## 6. Real model (optional)

Follow [docs/local-models.md](docs/local-models.md), then [USAGE.md](USAGE.md) section 2.

## Uninstall

Delete the folder. State and keys the Manager creates live under your user profile (`dispatch keys` and `dispatch uninstall --help` describe them).
