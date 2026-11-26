# Local models

No model ships here. The agent was developed against Qwen coder models; larger ones do much better on the held-out tasks, so use the biggest your hardware allows.

## Guided setup (recommended for Ollama)

Run the PowerShell setup script (works on stock Windows PowerShell 5.1 and PowerShell 7 with **zero Python** required for Forth64 + Ollama; Manager `manager/` separately requires Python 3.11+, which `-InstallPython` can install via `winget`):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-fam.ps1 -DryRun
pwsh -File scripts\setup-fam.ps1 -InstallOllama
```

The catalog in `templates/models.catalog.json` lists the vetted tiers (`qwen2.5-coder:7b`, `qwen2.5-coder:14b`, and `qwen3-coder:30b-a3b-q4_K_M`), checks free disk space before pulling, and prints the `LLAMA_SERVER_URL` / `LLAMA_SERVER_MODEL` lines for `forth\forth.exe agent`.

**Option 1, Ollama (server mode).** Install Ollama from its maker, pull a coder model (`ollama pull <tag>`), then:

```powershell
$env:LLAMA_SERVER_URL = 'http://localhost:11434'
$env:LLAMA_SERVER_MODEL = '<tag you pulled>'
```

`agent_sidecar.cmd` sees `LLAMA_SERVER_URL` and hands over to `agent_server.ps1`, which posts to `<url>/v1/chat/completions`.

**Option 2, llama.cpp CLI.** Put `llama-cli.exe` on PATH (or set `LLAMA_CLI`) and set `LLAMA_MODEL` to a GGUF file. Without `LLAMA_MODEL` the sidecar looks for `forth\models\qwen2.5-coder-14b-instruct-q4_k_m.gguf`, then `...7b-instruct-q5_k_m.gguf`.

Memory is the limit: a 7B q5 model needs roughly 6 GB of VRAM or RAM, a 14B q4 about 10 GB, a 30B mixture-of-experts model more than 16 GB of combined memory. The prompt plus reply fits a 4096-token context.

Expected result is not guaranteed: this path needs a model and has not been run in CI. The mock tests in [INSTALL.md](../INSTALL.md) step 3 prove the plumbing.
