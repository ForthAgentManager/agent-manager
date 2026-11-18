@echo off
setlocal
cd /d "%~dp0"
set "JDIR=."
if defined AGENT_JOB_DIR set "JDIR=%AGENT_JOB_DIR%"

rem Server mode: when a resident llama-server is configured, hand off to the HTTP
rem sidecar (model stays in VRAM -- no per-call reload) and return its exit code.
if defined LLAMA_SERVER_URL goto server_mode

if not defined LLAMA_CLI if exist "%~dp0tools\llama\llama-cli.exe" set "LLAMA_CLI=%~dp0tools\llama\llama-cli.exe"
if not defined LLAMA_CLI set "LLAMA_CLI=llama-cli.exe"
rem Prefer the 14B retained by the 2026-07-21 A/B (72.3% held-out vs the 7B's
rem 35.7%, and 30% faster); fall back to the 7B when the 9 GB file is absent,
rem since neither model ships in the repo. See benchmark/heldout/RESULTS-2026-07-21.md.
if not defined LLAMA_MODEL if exist "%~dp0models\qwen2.5-coder-14b-instruct-q4_k_m.gguf" set "LLAMA_MODEL=%~dp0models\qwen2.5-coder-14b-instruct-q4_k_m.gguf"
if not defined LLAMA_MODEL if exist "%~dp0models\qwen2.5-coder-7b-instruct-q5_k_m.gguf" set "LLAMA_MODEL=%~dp0models\qwen2.5-coder-7b-instruct-q5_k_m.gguf"
rem -c 4096: ~7 KB prompt (~2k tokens) + 768 output fits with headroom. The 14B
rem also loads at 8K but peaks at 11,126 MiB of 12,288 MiB for no measured gain.
if not defined LLAMA_ARGS set "LLAMA_ARGS=-ngl 99 -c 4096 -n 768 --temp 0.1 --single-turn --simple-io --no-warmup -rea off --no-display-prompt --no-show-timings"

if not defined LLAMA_MODEL (
    >"%JDIR%\agent_reply.txt" type nul
    >"%JDIR%\agent_stderr.txt" echo LLAMA_MODEL is not set. Set it to the full path of a coder GGUF model.
    exit /b 2
)

rem <NUL gives llama-cli's stdin an immediate EOF. The prompt is passed with -f
rem (a file), and in this build --single-turn is only non-interactive when the
rem first turn comes from --prompt, so with -f it still enters conversation mode
rem and waits for a turn. Under the harness, forth spawns this via CreateProcess
rem with a blocking (non-inherited) console stdin, so that read never returns and
rem the whole trial hangs with the GPU idle. Feeding NUL makes the turn read hit
rem EOF, so it generates the single response and exits. (Alternative: add -no-cnv
rem for raw one-shot mode, but that drops the chat template the 15/15 run used.)
"%LLAMA_CLI%" -m "%LLAMA_MODEL%" -f "%JDIR%\agent_prompt.txt" %LLAMA_ARGS% <NUL >"%JDIR%\agent_reply.txt" 2>"%JDIR%\agent_stderr.txt"
set "AGENT_EXIT=%ERRORLEVEL%"

rem The measurement harness sets AGENT_TRACE_FILE so every completion survives
rem later retry rounds overwriting agent_reply.txt. Normal interactive runs do
rem not set it and retain the original behavior.
if defined AGENT_TRACE_FILE (
    >>"%AGENT_TRACE_FILE%" echo ::AGENT_REPLY_BEGIN::
    >>"%AGENT_TRACE_FILE%" type "%JDIR%\agent_reply.txt"
    >>"%AGENT_TRACE_FILE%" echo ::AGENT_REPLY_END::
)

exit /b %AGENT_EXIT%

:server_mode
pwsh -NoProfile -ExecutionPolicy Bypass -File "%~dp0agent_server.ps1"
exit /b %ERRORLEVEL%
