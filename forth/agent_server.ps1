# ============================================================================
# agent_server.ps1 -- server-mode sidecar.
#
# When LLAMA_SERVER_URL is set, agent_sidecar.cmd calls this INSTEAD of spawning
# a fresh llama-cli per round. It POSTs the prompt to a resident llama-server
# (the model stays in VRAM -- no per-call reload) and writes the assistant reply
# to agent_reply.txt. The handshake is identical to the llama-cli path
# (agent_prompt.txt in; agent_reply.txt + agent_stderr.txt out; optional
# AGENT_TRACE_FILE archive), so the parent agent (agent.f) is unchanged.
#
# The /v1/chat/completions endpoint applies the model's chat template, matching
# the conversation-mode llama-cli path that produced the 15/15 result -- but the
# reply is just the assistant answer (no banner / prompt echo), which ag-extract
# handles the same way (it selects the last fenced block).
# ============================================================================
$ErrorActionPreference = 'Stop'

$dir        = $PSScriptRoot
if (-not [string]::IsNullOrWhiteSpace($env:AGENT_JOB_DIR)) {
    if ([IO.Path]::IsPathRooted($env:AGENT_JOB_DIR)) {
        $dir = $env:AGENT_JOB_DIR
    } else {
        $dir = Join-Path $PSScriptRoot $env:AGENT_JOB_DIR
    }
}
$promptPath = Join-Path $dir 'agent_prompt.txt'
$replyPath  = Join-Path $dir 'agent_reply.txt'
$errPath    = Join-Path $dir 'agent_stderr.txt'
$utf8       = [Text.UTF8Encoding]::new($false)

# Start both outputs empty so a failure cannot leave a stale reply behind.
[IO.File]::WriteAllText($replyPath, '', $utf8)
[IO.File]::WriteAllText($errPath, '', $utf8)

$url = $env:LLAMA_SERVER_URL
if ([string]::IsNullOrWhiteSpace($url)) {
    [IO.File]::WriteAllText($errPath, 'LLAMA_SERVER_URL is not set', $utf8)
    exit 2
}

$temp = 0.1
if ($env:LLAMA_TEMP) {
    try { $temp = [double]::Parse($env:LLAMA_TEMP, [Globalization.CultureInfo]::InvariantCulture) } catch {}
}
$maxTokens = 768
if ($env:LLAMA_NPREDICT) { try { $maxTokens = [int]$env:LLAMA_NPREDICT } catch {} }

# Ollama's OpenAI-compatible endpoint requires an explicit model. Keep this
# separate from LLAMA_MODEL, which the local llama-cli path uses as a GGUF file.
$model = $env:LLAMA_SERVER_MODEL
if ([string]::IsNullOrWhiteSpace($model)) { $model = 'qwen3-coder:30b-a3b-q4_K_M' }

$text = ''
try {
    $prompt = [IO.File]::ReadAllText($promptPath)
    $body = @{
        model        = $model
        messages     = @(@{ role = 'user'; content = $prompt })
        temperature  = $temp
        max_tokens   = $maxTokens
        cache_prompt = $true      # reuse the large fixed instruction prefix across calls
        stream       = $false
    } | ConvertTo-Json -Depth 6 -Compress
    $resp = Invoke-RestMethod -Uri "$url/v1/chat/completions" -Method Post `
        -ContentType 'application/json; charset=utf-8' `
        -Body ($utf8.GetBytes($body)) -TimeoutSec 300
    $text = [string]$resp.choices[0].message.content
    if ($null -eq $text) { $text = '' }
    [IO.File]::WriteAllText($replyPath, $text, $utf8)
} catch {
    [IO.File]::WriteAllText($errPath, "server sidecar error: $($_.Exception.Message)", $utf8)
    exit 2
}

# Mirror the llama-cli path's trace so measure_agent.ps1 can archive every reply.
if ($env:AGENT_TRACE_FILE) {
    [IO.File]::AppendAllText($env:AGENT_TRACE_FILE, "::AGENT_REPLY_BEGIN::`n$text`n::AGENT_REPLY_END::`n", $utf8)
}
exit 0
