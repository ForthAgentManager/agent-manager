<#
.SYNOPSIS
One-step setup for Agent Manager: prerequisites, provider CLIs, host profile, config and checks.

.DESCRIPTION
Takes a fresh Agent Manager download to a working Manager. Works on Windows PowerShell 5.1
(powershell.exe) and PowerShell 7 (pwsh.exe).

1. Checks Python 3.11+ (the py launcher) and git; offers winget installs, only after you confirm.
2. Finds the provider CLIs (Claude Code, Codex, Antigravity, Vibe) and asks each CLI whether it is
   signed in. No token or credential file is read or copied.
3. Creates this computer's host profile (manager\hosts\<computer>.json, from
   templates\host.example.json) and fills in manager\config.json with your default workspace and
   the CLI paths. An existing host profile or customised config is kept unless you agree (or pass
   -Force). Lanes whose CLI is missing are paused with reason no_cli.
4. Optionally runs scripts\setup-fam.ps1 to set up a local model with Ollama.
5. Runs dispatch selftest, registry check and roles show, then prints what to do next.

Safe to re-run. Never writes API keys.

.PARAMETER Workspace
Default workspace: the folder your projects are in. Asked for when omitted (default: the folder
that contains this download).

.PARAMETER StateRoot
Where Agent Manager keeps its ledger, pools and run state (default: .\state).

.PARAMETER LocalModels
Also run scripts\setup-fam.ps1 to set up a local model.

.PARAMETER SkipLocalModels
Do not offer the local model setup.

.PARAMETER Force
Replace this computer's existing host profile and update a customised config.json without asking.

.PARAMETER Yes
Accept the defaults: install missing prerequisites with winget and use the default workspace. It
does not replace an existing host profile or customised config (use -Force) and does not set up a
local model (use -LocalModels).

.PARAMETER DryRun
Show what would happen as JSON. Installs nothing and writes nothing.

.EXAMPLE
powershell -ExecutionPolicy Bypass -File .\install.ps1

.EXAMPLE
.\install.ps1 -DryRun
#>
[CmdletBinding()]
param(
    [string]$Workspace = '',
    [string]$StateRoot = '',
    [switch]$LocalModels,
    [switch]$SkipLocalModels,
    [switch]$Force,
    [switch]$Yes,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RepoRoot = $PSScriptRoot
$ManagerDir = Join-Path $RepoRoot 'manager'
$SetupFam = Join-Path (Join-Path $RepoRoot 'scripts') 'setup-fam.ps1'
$QuickstartDoc = 'docs\orchestration-quickstart.md'

function Invoke-Native {
    # Run a native command; return exit code, stdout lines and stderr lines separately.
    param([string]$FilePath, [string[]]$Arguments = @(), [string]$WorkingDirectory = $RepoRoot)
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    Push-Location -LiteralPath $WorkingDirectory
    try {
        $stdout = New-Object System.Collections.Generic.List[string]
        $stderr = New-Object System.Collections.Generic.List[string]
        $items = & $FilePath @Arguments 2>&1
        $code = $LASTEXITCODE
        foreach ($item in @($items)) {
            if ($item -is [System.Management.Automation.ErrorRecord]) { $stderr.Add([string]$item) }
            else { $stdout.Add([string]$item) }
        }
        return [ordered]@{ exit_code = $code; stdout = @($stdout.ToArray()); stderr = @($stderr.ToArray()) }
    } catch {
        return [ordered]@{ exit_code = 1; stdout = @(); stderr = @([string]$_.Exception.Message) }
    } finally {
        Pop-Location
        $ErrorActionPreference = $prevEap
    }
}

function Confirm-Action {
    param([string]$Prompt, [bool]$AutoYes, [bool]$DefaultYes = $true)
    if ($AutoYes) { return $true }
    $suffix = '[y/N]'
    if ($DefaultYes) { $suffix = '[Y/n]' }
    $reply = Read-Host "$Prompt $suffix"
    if ([string]::IsNullOrWhiteSpace($reply)) { return $DefaultYes }
    $norm = $reply.Trim().ToLowerInvariant()
    return ($norm -eq 'y' -or $norm -eq 'yes')
}

function Find-Python {
    # Python 3.11+ through the py launcher, else python on PATH. Returns the command as an array.
    $candidates = New-Object System.Collections.Generic.List[object]
    $py = Get-Command 'py' -ErrorAction SilentlyContinue
    if ($null -ne $py) {
        foreach ($tag in @('-3.11', '-3.12', '-3.13', '-3')) { $candidates.Add(@($py.Source, $tag)) }
    }
    $python = Get-Command 'python' -ErrorAction SilentlyContinue
    if ($null -ne $python) { $candidates.Add(@($python.Source)) }
    foreach ($cand in $candidates) {
        $exe = $cand[0]
        $rest = @()
        if ($cand.Count -gt 1) { $rest = @($cand[1..($cand.Count - 1)]) }
        $res = Invoke-Native -FilePath $exe -Arguments ($rest + @('--version'))
        $text = (($res.stdout + $res.stderr) -join ' ')
        if ($res.exit_code -eq 0 -and $text -match 'Python\s+(\d+)\.(\d+)\.(\d+)') {
            $major = [int]$Matches[1]; $minor = [int]$Matches[2]
            if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 11)) {
                return [ordered]@{ command = @($cand); version = "$($Matches[1]).$($Matches[2]).$($Matches[3])" }
            }
        }
    }
    return $null
}

function Format-Command {
    param([object[]]$Command)
    $parts = foreach ($c in $Command) { $leaf = Split-Path -Leaf ([string]$c); if ($leaf -match '\.exe$') { $leaf -replace '\.exe$', '' } else { [string]$c } }
    return ($parts -join ' ')
}

function Invoke-Python {
    param([object[]]$Python, [string[]]$Arguments)
    $exe = [string]$Python[0]
    $rest = @()
    if ($Python.Count -gt 1) { $rest = @($Python[1..($Python.Count - 1)] | ForEach-Object { [string]$_ }) }
    return Invoke-Native -FilePath $exe -Arguments ($rest + $Arguments) -WorkingDirectory $ManagerDir
}

$planned = New-Object System.Collections.Generic.List[string]
$warnings = New-Object System.Collections.Generic.List[string]

# 1. Prerequisites -------------------------------------------------------------------------------
$python = Find-Python
$git = Get-Command 'git' -ErrorAction SilentlyContinue
$winget = Get-Command 'winget' -ErrorAction SilentlyContinue

if (-not $DryRun) { Write-Host '=== Agent Manager setup ===' }

if ($null -eq $python) {
    $planned.Add('Install Python 3.11: winget install -e --id Python.Python.3.11')
    if (-not $DryRun) {
        if ($null -eq $winget) {
            [Console]::Error.WriteLine('Python 3.11+ is missing and winget is not available. Install it from https://www.python.org/downloads/ and run install.ps1 again.')
            exit 3
        }
        if (-not (Confirm-Action -Prompt 'Python 3.11+ is missing. Install Python 3.11 with winget?' -AutoYes:([bool]$Yes))) {
            [Console]::Error.WriteLine('Agent Manager needs Python 3.11+. Install it and run install.ps1 again.')
            exit 3
        }
        & winget install -e --id Python.Python.3.11
        if ($LASTEXITCODE -ne 0) {
            [Console]::Error.WriteLine("winget install Python.Python.3.11 failed (exit $LASTEXITCODE). Install Python 3.11+ from https://www.python.org/downloads/ and run install.ps1 again.")
            exit 3
        }
        $python = Find-Python
        if ($null -eq $python) {
            Write-Host 'Python was installed. Open a new terminal so it is on PATH, then run install.ps1 again.'
            exit 0
        }
    }
}
if ($null -eq $git) {
    $planned.Add('Install git: winget install -e --id Git.Git')
    if (-not $DryRun) {
        if ($null -ne $winget -and (Confirm-Action -Prompt 'git is missing (run files need a git project). Install Git with winget?' -AutoYes:([bool]$Yes))) {
            & winget install -e --id Git.Git
        } else {
            $warnings.Add('git is missing: run files need a git project. Install it from https://git-scm.com/download/win')
        }
    }
}

$pyLabel = 'py -3.11'
if ($null -ne $python) { $pyLabel = Format-Command -Command $python.command }

# 2-3. Workspace, CLIs, host profile, config -----------------------------------------------------
if ([string]::IsNullOrWhiteSpace($Workspace)) {
    $defaultWorkspace = Split-Path -Parent $RepoRoot
    if ($DryRun -or $Yes) {
        $Workspace = $defaultWorkspace
    } else {
        $reply = Read-Host "Default workspace: the folder your projects are in [$defaultWorkspace]"
        if ([string]::IsNullOrWhiteSpace($reply)) { $Workspace = $defaultWorkspace } else { $Workspace = $reply.Trim() }
    }
}

$plan = $null
$applied = $null
$installArgs = @('-B', '-m', 'dispatch.install', '--json', '--workspace', $Workspace)
if (-not [string]::IsNullOrWhiteSpace($StateRoot)) { $installArgs += @('--state-root', $StateRoot) }

if ($null -ne $python) {
    $res = Invoke-Python -Python $python.command -Arguments ($installArgs + @('--dry-run'))
    if ($res.exit_code -ne 0) {
        [Console]::Error.WriteLine("Setup planning failed: $($res.stderr -join ' ')")
        exit 4
    }
    $plan = ($res.stdout -join "`n") | ConvertFrom-Json
    foreach ($action in @($plan.actions)) { $planned.Add([string]$action) }

    if (-not $DryRun) {
        foreach ($product in @('claude', 'codex', 'agy', 'vibe')) {
            $info = $plan.agents.$product
            $state = 'missing'
            if ($info.installed) { $state = "found (sign-in: $($info.signed_in))" }
            Write-Host ("  {0,-7} {1}" -f $product, $state)
        }
        $forceHost = [bool]$Force
        $forceConfig = [bool]$Force
        # -Yes keeps existing files without asking; only -Force or an interactive yes replaces them.
        if (-not $Force -and -not $Yes -and $plan.host_profile.action -eq 'keep') {
            $forceHost = Confirm-Action -Prompt "A host profile for this computer exists ($(Split-Path -Leaf $plan.host_profile.path)). Replace it?" -AutoYes:$false -DefaultYes:$false
        }
        if (-not $Force -and -not $Yes -and $plan.config.action -eq 'keep') {
            $forceConfig = Confirm-Action -Prompt 'manager\config.json has been customised. Update its default_workspace and CLI paths?' -AutoYes:$false -DefaultYes:$false
        }
        $applyArgs = $installArgs
        if ($forceHost) { $applyArgs += '--force-host' }
        if ($forceConfig) { $applyArgs += '--force-config' }
        $res = Invoke-Python -Python $python.command -Arguments $applyArgs
        if ($res.exit_code -ne 0) {
            [Console]::Error.WriteLine("Setup failed: $($res.stderr -join ' ')")
            exit 4
        }
        $applied = ($res.stdout -join "`n") | ConvertFrom-Json
        foreach ($action in @($applied.actions)) { Write-Host "  - $action" }
        foreach ($note in @($applied.sign_in_needed)) { $warnings.Add([string]$note) }
        if (-not $applied.workspace.exists) { $warnings.Add("The default workspace does not exist yet: $($applied.workspace.path)") }
    }
} else {
    $planned.Add('Then run install.ps1 again to scan the CLIs and write the host profile and config')
}

# 4. Local models (optional) ---------------------------------------------------------------------
$runLocal = [bool]$LocalModels
if (-not $runLocal -and -not $SkipLocalModels -and -not $Yes -and -not $DryRun) {
    $runLocal = Confirm-Action -Prompt 'Set up a local model with Ollama now (scripts\setup-fam.ps1; downloads several GB)?' -AutoYes:$false -DefaultYes:$false
}
if ($runLocal) {
    $planned.Add('Run scripts\setup-fam.ps1 (local model setup)')
    if (-not $DryRun) {
        $setupArgs = @()
        if ($Yes) { $setupArgs += '-Yes' }
        & $SetupFam @setupArgs
    }
} elseif ($DryRun -and -not $SkipLocalModels) {
    $planned.Add('Offer scripts\setup-fam.ps1 for a local model (pass -LocalModels to run it, -SkipLocalModels to skip)')
}

# 5. Checks --------------------------------------------------------------------------------------
$verification = [ordered]@{}
if ($null -ne $python) {
    $checks = [ordered]@{
        selftest       = @('-B', '-m', 'dispatch', 'selftest')
        registry_check = @('-B', '-m', 'dispatch', 'registry', 'check')
        roles_show     = @('-B', '-m', 'dispatch', 'roles', 'show')
    }
    $hostReady = (-not $DryRun) -or ($plan.host_profile.action -eq 'keep')
    foreach ($name in $checks.Keys) {
        if ($name -eq 'roles_show' -and -not $hostReady) {
            $verification[$name] = [ordered]@{ ran = $false; reason = 'needs the host profile this install creates' }
            continue
        }
        $res = Invoke-Python -Python $python.command -Arguments $checks[$name]
        $verification[$name] = [ordered]@{ ran = $true; exit_code = $res.exit_code; output = @($res.stdout | Select-Object -First 12) }
        if (-not $DryRun) {
            Write-Host ''
            Write-Host "> $pyLabel $($checks[$name][1..($checks[$name].Count - 1)] -join ' ')"
            foreach ($line in @($res.stdout | Select-Object -First 12)) { Write-Host "  $line" }
            if ($res.exit_code -ne 0) { $warnings.Add("$name exited with code $($res.exit_code)") }
        }
    }
}

$nextSteps = @(
    'cd manager',
    'Sign in to any CLI that is not signed in (claude auth login, codex login).',
    "Tell Agent Manager your Claude usage: $pyLabel -B -m dispatch pools set anthropic --pct-5h <n> --pct-week <n>",
    "Walk through a real run: $QuickstartDoc"
)

if ($DryRun) {
    $payload = [ordered]@{
        dry_run         = $true
        prerequisites   = [ordered]@{
            python  = $(if ($null -ne $python) { [ordered]@{ command = $pyLabel; version = $python.version } } else { $null })
            git     = ($null -ne $git)
            winget  = ($null -ne $winget)
        }
        workspace       = $Workspace
        planned_actions = @($planned.ToArray())
        install_plan    = $plan
        verification    = $verification
        next_steps      = $nextSteps
    }
    [Console]::Out.WriteLine(($payload | ConvertTo-Json -Depth 8))
    exit 0
}

Write-Host ''
foreach ($w in $warnings) { Write-Host "! $w" }
Write-Host ''
Write-Host 'Next:'
$i = 1
foreach ($step in $nextSteps) { Write-Host "  $i. $step"; $i++ }
exit 0
