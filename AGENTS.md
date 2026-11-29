# For AI agents

Rules: stay inside this repository; never write API keys to any file; ask the user before downloading models or tools; do not run external-provider lanes unless the user enabled them.

Prerequisites: Windows 10/11 x64, PowerShell 7 (`pwsh`), Python 3.11 as `py -3.11`, and pytest (`py -3.11 -m pip install pytest`; ask the user first if it is missing). No model, network or compiler is needed for steps 1-6.

Run in order. Each step starts from the repository root (`cd` there first, so every step works in a fresh shell), and each has a success check. Stop at the first failure and read [docs/troubleshooting.md](docs/troubleshooting.md). The shell is PowerShell, so `<` redirection is wrapped in `cmd /c`.

1. `cd forth; '2 3 + .' | .\forth.exe`. Success: output contains `5  ok`.
2. `cd forth; cmd /c ".\forth.exe agent agent_test < NUL"`. Success: the last line is `ALL FORTH AGENT TESTS PASSED`. (Lines like `ASSERTION FAILED ... 9 <> 999` before it are deliberate.)
3. `cd forth; cmd /c ".\forth.exe agent agent_learn_test < NUL"`. Success: the last line is `ALL AGENT LEARNING TESTS PASSED`.
4. `cd manager; py -3.11 -B -m dispatch selftest`. Success: the first line starts with `Selftest (` and ends with `: OK`.
5. `cd manager; py -3.11 -B -m pytest -q -p no:cacheprovider tests test_worker_hub.py`. Takes 1-3 minutes, so use a timeout of at least 300 seconds. Success: the last line starts with `234 passed`.
6. Only if you changed files: `py -3.11 -B scripts\check-public-tree.py --tracked .`. Success: the only finding is `forth/forth.exe` reported as a binary. The script exits with code 1 whenever it reports any finding, including that one.

Steps 2 and 3 write scratch files (`agent_prompt.txt`, `jobs\`, `skills\` ...) into `forth/`; they are git-ignored. A real model is only needed for [USAGE.md](USAGE.md) section 2.
