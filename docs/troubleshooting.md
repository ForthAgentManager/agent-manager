# Troubleshooting

| Symptom | Cause and fix |
|---|---|
| First start of `forth.exe` (or any new `.exe`) pauses about a minute | An antivirus scans a never-seen executable. Wait once, or run it once before depending on timeouts. |
| `'<' operator is reserved` or similar in PowerShell for `... < NUL` | PowerShell has no `<` redirection. Use `cmd /c ".\forth.exe agent agent_test < NUL"`. |
| `Cannot match COMPUTERNAME='...' to any host` | No host profile matches your PC. Use `--host hosta`, or copy `templates/host.example.json` to `manager/hosts/<name>.json` and set `computer_names`. |
| `LLAMA_MODEL is not set. Set it to the full path of a coder GGUF model.` | CLI mode without a model. Set `LLAMA_MODEL`, or set `LLAMA_SERVER_URL` for server mode. |
| `LLAMA_SERVER_URL is not set` | `agent_server.ps1` was run directly; set the variable. |
| `Dispatch refused: WORKER_HUB_JOB or DISPATCH_PACKET is set` | The recursion guard: a worker may not dispatch workers. Unset the variable in a normal shell. |
| `ASSERTION FAILED ... 9 <> 999` during `agent_test` | Deliberate negative test. Only the last line matters. |
| Tests leave `jobs\`, `agent_*.txt` in `forth\` | Normal scratch output; git-ignored. |
