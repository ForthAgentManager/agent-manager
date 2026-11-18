# Agent Manager development workers

The launcher uses existing signed-in native CLIs. Its default workspace is set in `config.json` (see `templates/config.example.json`), and its default lane is Antigravity Gemini 4 Hydrogen High. Jobs run directly in the selected folder with search, read, edit, terminal, build, run, test, and evaluation access. Assign separate files or worktrees to concurrent editors.

| Lane | Worker | Use |
| --- | --- | --- |
| `hydrogen-high` | Antigravity Gemini 4 Hydrogen High | Default Antigravity worker |
| `sonnet` | Claude Code Sonnet, high effort | Independent review and difficult handbacks |
| `luna` | Native Codex GPT-6 Luna, high effort | Small parallel assignments |
| `terra` | Native Codex GPT-6.1 Terra, high effort, auto-resume | Implementation packets, independent work and second opinions |
| `terra-xhigh` | Native Codex GPT-6.1 Terra, xhigh effort, auto-resume | Harder Terra packets or after a verified Terra reasoning failure |

Write a UTF-8 prompt file with an objective, permitted edit scope, preservation requirements, acceptance criteria, and useful checks. Then run:

```powershell
py -3.11 -B manager\worker_hub.py doctor
py -3.11 -B manager\worker_hub.py start --lane hydrogen-high --workspace path\to\MyProject --category local-bug --prompt-file path\to\task.txt
py -3.11 -B manager\worker_hub.py status JOB
py -3.11 -B manager\worker_hub.py note JOB --outcome pass --verification "pytest tests/test_feature.py: 8 passed"
py -3.11 -B manager\worker_hub.py report
```

Use `run` in place of `start` to wait for the job. Logs and metadata live under `<workspace>\.worker-hub`. Inspect the output and changes, independently verify them, and record the outcome. CLI completion remains unverified until then.

Every worker prompt is prefixed as the implementing worker and must end with `STATUS: COMPLETE` or `STATUS: INCOMPLETE: <blocker>`; the job records this as `worker_status`. Codex lanes run with `--ignore-user-config` (no config.toml plugins, MCP servers or notify hooks; auth still from CODEX_HOME) and `--disable apps`. A Codex lane with `continue_rounds` resumes the same session (`codex exec resume <thread>`) with a continue prompt whenever a turn ends without `STATUS: COMPLETE`, within the job timeout; rounds are listed in `continuations`. Codex "Reconnecting..." stream messages are not counted as native errors. The detached runner breaks away from the launching shell's job object, so it survives the coordinator's tool call ending. Backups of the pre-2026-11-09 files are `*.bak-20261109`.

Results distinguish reasoning failure, scope failure, handback, infrastructure failure, and quota. Two verified reasoning failures in a category or a scope failure trigger advice to use a stronger lane or coordinator review. All Antigravity worker jobs require Hydrogen High. Workers are instructed not to launch other workers; Codex children also disable native subagents.

An older Antigravity copy-workspace adapter retains exact-version validation and an optional broad permissions profile. Its historical probes for 1.2.11 do not establish compatibility with a later 1.3.1 CLI. The native hub is independent of those adapter gates.

An older Terra MCP server can have missing Python dependencies and failed package downloads on some setups. The native Terra lane uses authenticated Codex directly and does not require that MCP environment. No worker lane silently falls back to paid API billing.

New-machine validation is recorded in the job ledger.
