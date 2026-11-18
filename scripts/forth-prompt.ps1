param(
    [string]$InitialPrompt = '',
    [string]$Python = $(if ($env:FORTH_AGENT_PYTHON) { $env:FORTH_AGENT_PYTHON } else { 'python' })
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()
$form = [Windows.Forms.Form]::new()
$form.Text = 'Forth Scout — Prompt'
$form.Size = [Drawing.Size]::new(850, 650)
$form.MinimumSize = [Drawing.Size]::new(550, 420)
$form.StartPosition = 'CenterScreen'
$layout = [Windows.Forms.TableLayoutPanel]::new()
$layout.Dock = 'Fill'; $layout.Padding = [Windows.Forms.Padding]::new(12)
$layout.ColumnCount = 1; $layout.RowCount = 5
$layout.RowStyles.Add([Windows.Forms.RowStyle]::new([Windows.Forms.SizeType]::AutoSize)) | Out-Null
$layout.RowStyles.Add([Windows.Forms.RowStyle]::new([Windows.Forms.SizeType]::Percent, 35)) | Out-Null
$layout.RowStyles.Add([Windows.Forms.RowStyle]::new([Windows.Forms.SizeType]::AutoSize)) | Out-Null
$layout.RowStyles.Add([Windows.Forms.RowStyle]::new([Windows.Forms.SizeType]::Percent, 65)) | Out-Null
$layout.RowStyles.Add([Windows.Forms.RowStyle]::new([Windows.Forms.SizeType]::AutoSize)) | Out-Null
$form.Controls.Add($layout)
$label = [Windows.Forms.Label]::new(); $label.Text = 'Prompt'; $label.AutoSize = $true
$layout.Controls.Add($label, 0, 0)
$inputBox = [Windows.Forms.TextBox]::new(); $inputBox.Multiline = $true; $inputBox.ScrollBars = 'Vertical'; $inputBox.Dock = 'Fill'; $inputBox.AcceptsReturn = $true; $inputBox.Text = $InitialPrompt
$layout.Controls.Add($inputBox, 0, 1)
$replyLabel = [Windows.Forms.Label]::new(); $replyLabel.Text = 'Model reply'; $replyLabel.AutoSize = $true
$layout.Controls.Add($replyLabel, 0, 2)
$outputBox = [Windows.Forms.TextBox]::new(); $outputBox.Multiline = $true; $outputBox.ReadOnly = $true; $outputBox.ScrollBars = 'Both'; $outputBox.WordWrap = $true; $outputBox.Dock = 'Fill'
$layout.Controls.Add($outputBox, 0, 3)
$buttons = [Windows.Forms.FlowLayoutPanel]::new(); $buttons.AutoSize = $true; $buttons.Dock = 'Fill'
$send = [Windows.Forms.Button]::new(); $send.Text = 'Send'; $send.AutoSize = $true
$stop = [Windows.Forms.Button]::new(); $stop.Text = 'Stop'; $stop.AutoSize = $true; $stop.Enabled = $false
$status = [Windows.Forms.Label]::new(); $status.Text = 'Qwen3 Coder 30B'; $status.AutoSize = $true; $status.Margin = [Windows.Forms.Padding]::new(12, 8, 0, 0)
$buttons.Controls.Add($send); $buttons.Controls.Add($stop); $buttons.Controls.Add($status); $layout.Controls.Add($buttons, 0, 4)
$form.AcceptButton = $send
$script:child = $null; $script:stdoutTask = $null; $script:stderrTask = $null
$timer = [Windows.Forms.Timer]::new(); $timer.Interval = 200
$send.Add_Click({
    if ([string]::IsNullOrWhiteSpace($inputBox.Text)) { $status.Text = 'Enter a prompt first.'; return }
    try {
        $resolvedPython = if (Test-Path -LiteralPath $Python -PathType Leaf) { $Python } else { (Get-Command $Python -ErrorAction SilentlyContinue).Source }
        if (-not $resolvedPython) { throw "Python not found: $Python (set -Python or `$env:FORTH_AGENT_PYTHON)" }
        $Python = $resolvedPython
        $info = [Diagnostics.ProcessStartInfo]::new(); $info.FileName = $Python
        $info.ArgumentList.Add((Join-Path $PSScriptRoot 'forth_prompt.py'))
        $info.UseShellExecute = $false; $info.CreateNoWindow = $true
        $info.RedirectStandardInput = $true; $info.RedirectStandardOutput = $true; $info.RedirectStandardError = $true
        $info.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
        $info.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
        $info.StandardErrorEncoding = [Text.UTF8Encoding]::new($false)
        $script:child = [Diagnostics.Process]::new(); $script:child.StartInfo = $info
        if (-not $script:child.Start()) { throw 'Could not start model request.' }
        $script:stdoutTask = $script:child.StandardOutput.ReadToEndAsync()
        $script:stderrTask = $script:child.StandardError.ReadToEndAsync()
        $script:child.StandardInput.Write($inputBox.Text); $script:child.StandardInput.Close()
        $outputBox.Clear(); $send.Enabled = $false; $stop.Enabled = $true; $status.Text = 'Waiting for model…'; $timer.Start()
    } catch { $outputBox.Text = $_.Exception.Message; $status.Text = 'Request failed.' }
})
$timer.Add_Tick({
    if ($null -eq $script:child -or -not $script:child.HasExited) { return }
    $timer.Stop(); $text = $script:stdoutTask.GetAwaiter().GetResult(); $err = $script:stderrTask.GetAwaiter().GetResult()
    if ($script:child.ExitCode -eq 0) { $outputBox.Text = $text; $status.Text = 'Reply complete.' }
    else { $outputBox.Text = $err; $status.Text = 'Request failed.' }
    $script:child.Dispose(); $script:child = $null; $send.Enabled = $true; $stop.Enabled = $false
})
$stop.Add_Click({ if ($script:child -and -not $script:child.HasExited) { $script:child.Kill($true) } })
$form.Add_FormClosing({ $timer.Stop(); if ($script:child -and -not $script:child.HasExited) { $script:child.Kill($true) } })
[void]$form.ShowDialog()
