<#
.SYNOPSIS
Guided prerequisite check, hardware probe, and local LLM setup for Agent Manager.

.DESCRIPTION
Compatible with both Windows PowerShell 5.1 (powershell.exe) and PowerShell 7 (pwsh.exe).
Requires zero Python to run. Probes GPU VRAM, system RAM, and free disk space,
recommends an Ollama coding model from templates/models.catalog.json, enforces
a disk-space safety guard, and optionally installs Python 3.12 / Ollama via winget
and pulls selected models after explicit confirmation (unless -Yes is passed).
#>
[CmdletBinding()]
param(
    [string[]]$Models = @(),
    [string]$CustomTag = '',
    [switch]$InstallPython,
    [switch]$InstallOllama,
    [switch]$SkipModel,
    [switch]$Yes,
    [switch]$Force,
    [switch]$DryRun,
    [int]$MockVramGb = -1,
    [int]$MockRamGb = -1,
    [int]$MockFreeDiskGb = -1
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$CatalogPath = Join-Path (Join-Path $RepoRoot 'templates') 'models.catalog.json'
$LocalConfigPath = Join-Path $RepoRoot 'forth-agent.local.json'
$ForthDir = Join-Path $RepoRoot 'forth'
$ForthExePath = Join-Path $ForthDir 'forth.exe'
$DiskHeadroomGb = 4.0

function Invoke-NativeQuiet {
    param(
        [string]$FilePath,
        [string[]]$Arguments = @()
    )
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $FilePath @Arguments 2>&1
        $code = $LASTEXITCODE
        return [ordered]@{
            exit_code = $code
            output    = @($output | ForEach-Object { [string]$_ })
        }
    } catch {
        return [ordered]@{
            exit_code = 1
            output    = @([string]$_.Exception.Message)
        }
    } finally {
        $ErrorActionPreference = $prevEap
    }
}

function Get-HardwareInfo {
    param(
        [string]$RootPath,
        [int]$OverrideVramGb,
        [int]$OverrideRamGb,
        [int]$OverrideFreeDiskGb
    )

    $vramGb = 0.0
    $gpuName = 'Unknown'
    $vramSource = 'unknown'

    if ($OverrideVramGb -ge 0) {
        $vramGb = [double]$OverrideVramGb
        $vramSource = 'mock'
        if ($OverrideVramGb -eq 0) {
            $gpuName = 'None (mock)'
        } else {
            $gpuName = 'Mock GPU'
        }
    } else {
        $nvidiaCmd = Get-Command 'nvidia-smi' -ErrorAction SilentlyContinue
        if ($null -ne $nvidiaCmd) {
            $nv = Invoke-NativeQuiet -FilePath $nvidiaCmd.Source -Arguments @(
                '--query-gpu=name,memory.total',
                '--format=csv,noheader,nounits'
            )
            if ($nv.exit_code -eq 0 -and $nv.output.Count -gt 0) {
                $bestMib = 0.0
                $bestName = ''
                foreach ($line in $nv.output) {
                    $trimmed = $line.Trim()
                    if ([string]::IsNullOrWhiteSpace($trimmed)) { continue }
                    $parts = $trimmed -split ','
                    if ($parts.Count -ge 2) {
                        $mibVal = 0.0
                        if ([double]::TryParse($parts[1].Trim(), [System.Globalization.NumberStyles]::Float, [System.Globalization.CultureInfo]::InvariantCulture, [ref]$mibVal)) {
                            if ($mibVal -gt $bestMib) {
                                $bestMib = $mibVal
                                $bestName = $parts[0].Trim()
                            }
                        }
                    }
                }
                if ($bestMib -gt 0) {
                    $vramGb = [math]::Round($bestMib / 1024.0, 1)
                    $gpuName = $bestName
                    $vramSource = 'nvidia-smi'
                }
            }
        }

        if ($vramSource -eq 'unknown') {
            try {
                $gpus = @(Get-CimInstance -ClassName Win32_VideoController -ErrorAction Stop)
                $bestBytes = 0.0
                $bestWmiName = ''
                foreach ($gpu in $gpus) {
                    $bytes = 0.0
                    if ($null -ne $gpu.AdapterRAM) {
                        $bytes = [double]$gpu.AdapterRAM
                    }
                    if ($bytes -gt $bestBytes) {
                        $bestBytes = $bytes
                        $bestWmiName = [string]$gpu.Name
                    } elseif ([string]::IsNullOrWhiteSpace($bestWmiName) -and -not [string]::IsNullOrWhiteSpace([string]$gpu.Name)) {
                        $bestWmiName = [string]$gpu.Name
                    }
                }
                if ($bestBytes -gt 0) {
                    $vramGb = [math]::Round($bestBytes / 1GB, 1)
                }
                if (-not [string]::IsNullOrWhiteSpace($bestWmiName)) {
                    $gpuName = $bestWmiName
                }
                $vramSource = 'wmi'
            } catch {
                $vramSource = 'unknown'
            }
        }
    }

    $ramGb = 0.0
    $ramSource = 'unknown'
    if ($OverrideRamGb -ge 0) {
        $ramGb = [double]$OverrideRamGb
        $ramSource = 'mock'
    } else {
        try {
            $cs = Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop
            if ($null -ne $cs -and $null -ne $cs.TotalPhysicalMemory) {
                $ramGb = [math]::Round(([double]$cs.TotalPhysicalMemory) / 1GB, 1)
                $ramSource = 'wmi'
            }
        } catch {
            $ramSource = 'unknown'
        }
    }

    $freeDiskGb = 0.0
    $diskSource = 'unknown'
    $driveRoot = ''
    try {
        $driveRoot = [System.IO.Path]::GetPathRoot($RootPath)
    } catch {
        $driveRoot = ''
    }

    if ($OverrideFreeDiskGb -ge 0) {
        $freeDiskGb = [double]$OverrideFreeDiskGb
        $diskSource = 'mock'
    } else {
        try {
            if (-not [string]::IsNullOrWhiteSpace($driveRoot)) {
                $di = New-Object System.IO.DriveInfo($driveRoot)
                $freeDiskGb = [math]::Round(([double]$di.AvailableFreeSpace) / 1GB, 1)
                $diskSource = 'drive'
            }
        } catch {
            $diskSource = 'unknown'
        }
    }

    return [ordered]@{
        vram_gb      = $vramGb
        ram_gb       = $ramGb
        free_disk_gb = $freeDiskGb
        gpu_name     = $gpuName
        vram_source  = $vramSource
        ram_source   = $ramSource
        disk_source  = $diskSource
        drive_root   = $driveRoot
    }
}

function Get-PrerequisiteInfo {
    param([string]$ExpectedForthExe)

    $pythonAvailable = $false
    $pythonCommand = $null
    $pythonVersion = $null

    $pyCmd = Get-Command 'py' -ErrorAction SilentlyContinue
    if ($null -ne $pyCmd) {
        foreach ($verTag in @('-3.11', '-3.12', '-3')) {
            $res = Invoke-NativeQuiet -FilePath $pyCmd.Source -Arguments @($verTag, '--version')
            if ($res.exit_code -eq 0 -and $res.output.Count -gt 0) {
                $verText = ($res.output -join ' ').Trim()
                if ($verText -match 'Python\s+(\d+)\.(\d+)\.(\d+)') {
                    $major = [int]$Matches[1]
                    $minor = [int]$Matches[2]
                    if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 11)) {
                        $pythonAvailable = $true
                        $pythonCommand = "py $verTag"
                        $pythonVersion = "$($Matches[1]).$($Matches[2]).$($Matches[3])"
                        break
                    }
                }
            }
        }
    }

    if (-not $pythonAvailable) {
        $pythonCmd = Get-Command 'python' -ErrorAction SilentlyContinue
        if ($null -ne $pythonCmd) {
            $res = Invoke-NativeQuiet -FilePath $pythonCmd.Source -Arguments @('--version')
            if ($res.exit_code -eq 0 -and $res.output.Count -gt 0) {
                $verText = ($res.output -join ' ').Trim()
                if ($verText -match 'Python\s+(\d+)\.(\d+)\.(\d+)') {
                    $major = [int]$Matches[1]
                    $minor = [int]$Matches[2]
                    if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 11)) {
                        $pythonAvailable = $true
                        $pythonCommand = 'python'
                        $pythonVersion = "$($Matches[1]).$($Matches[2]).$($Matches[3])"
                    }
                }
            }
        }
    }

    $ollamaCmd = Get-Command 'ollama' -ErrorAction SilentlyContinue
    $ollamaAvailable = ($null -ne $ollamaCmd)
    $ollamaPath = $null
    if ($ollamaAvailable) {
        $ollamaPath = $ollamaCmd.Source
    }

    $wingetCmd = Get-Command 'winget' -ErrorAction SilentlyContinue
    $wingetAvailable = ($null -ne $wingetCmd)
    $wingetPath = $null
    if ($wingetAvailable) {
        $wingetPath = $wingetCmd.Source
    }

    $forthAvailable = Test-Path -LiteralPath $ExpectedForthExe -PathType Leaf

    return [ordered]@{
        python_available    = $pythonAvailable
        python_command      = $pythonCommand
        python_version      = $pythonVersion
        ollama_available    = $ollamaAvailable
        ollama_path         = $ollamaPath
        winget_available    = $wingetAvailable
        winget_path         = $wingetPath
        forth_exe_available = $forthAvailable
    }
}

function Confirm-Action {
    param(
        [string]$Prompt,
        [bool]$AutoYes
    )
    if ($AutoYes) {
        return $true
    }
    $reply = Read-Host "$Prompt [Y/n]"
    if ([string]::IsNullOrWhiteSpace($reply)) {
        return $true
    }
    $norm = $reply.Trim().ToLowerInvariant()
    return ($norm -eq 'y' -or $norm -eq 'yes')
}

if (-not (Test-Path -LiteralPath $CatalogPath -PathType Leaf)) {
    Write-Error "Model catalog not found at expected relative path: templates/models.catalog.json"
    exit 1
}

$catalog = Get-Content -LiteralPath $CatalogPath -Raw -Encoding UTF8 | ConvertFrom-Json
$catalogById = @{}
foreach ($entry in $catalog.models) {
    $catalogById[$entry.id] = $entry
}

$hw = Get-HardwareInfo -RootPath $RepoRoot -OverrideVramGb $MockVramGb -OverrideRamGb $MockRamGb -OverrideFreeDiskGb $MockFreeDiskGb
$prereqs = Get-PrerequisiteInfo -ExpectedForthExe $ForthExePath

# Recommendation logic
$vram = [double]$hw.vram_gb
$ram = [double]$hw.ram_gb
if ($vram -ge 11 -and $ram -ge 16) {
    $recommendedModelId = 'qwen14b'
} else {
    $recommendedModelId = 'qwen7b'
}

# Compatibility evaluation per catalog model
$compatList = New-Object System.Collections.Generic.List[string]
foreach ($entry in $catalog.models) {
    $isCompat = $false
    if ($entry.id -eq 'qwen7b') {
        # 7B fallback supports CPU-only machines with >= 12 GB RAM as well as small GPUs
        $isCompat = ($ram -ge [double]$entry.min_ram_gb)
    } else {
        $isCompat = ($vram -ge [double]$entry.min_vram_gb -and $ram -ge [double]$entry.min_ram_gb)
    }
    if ($isCompat) {
        $compatList.Add([string]$entry.id)
    }
}

# Normalize requested model tokens (supports comma-separated args via powershell -File)
$requestedTokens = New-Object System.Collections.Generic.List[string]
foreach ($rawItem in $Models) {
    if ([string]::IsNullOrWhiteSpace($rawItem)) { continue }
    foreach ($part in ($rawItem -split ',')) {
        $trimmed = $part.Trim()
        if (-not [string]::IsNullOrWhiteSpace($trimmed)) {
            $requestedTokens.Add($trimmed)
        }
    }
}

$selectedList = New-Object System.Collections.Generic.List[object]
$seenKeys = @{}

if (-not $SkipModel) {
    if ($requestedTokens.Count -eq 0 -and [string]::IsNullOrWhiteSpace($CustomTag)) {
        $requestedTokens.Add($recommendedModelId)
    }

    foreach ($token in $requestedTokens) {
        $resolvedId = $token
        if ($token -eq 'auto') {
            $resolvedId = $recommendedModelId
        }
        if (-not $catalogById.ContainsKey($resolvedId)) {
            $validIds = ($catalog.models | ForEach-Object { $_.id }) -join ', '
            Write-Error "Unknown model id '$token'. Valid catalog ids: $validIds, auto"
            exit 1
        }
        if (-not $seenKeys.ContainsKey($resolvedId)) {
            $seenKeys[$resolvedId] = $true
            $m = $catalogById[$resolvedId]
            $selectedList.Add([ordered]@{
                id         = [string]$m.id
                name       = [string]$m.name
                ollama_tag = [string]$m.ollama_tag
                size_gb    = [double]$m.size_gb
                source     = 'catalog'
            })
        }
    }

    if (-not [string]::IsNullOrWhiteSpace($CustomTag)) {
        $trimmedTag = $CustomTag.Trim()
        if (-not $seenKeys.ContainsKey("custom:$trimmedTag")) {
            $seenKeys["custom:$trimmedTag"] = $true
            $selectedList.Add([ordered]@{
                id         = 'custom'
                name       = $trimmedTag
                ollama_tag = $trimmedTag
                size_gb    = 0.0
                source     = 'custom_tag'
            })
        }
    }
}

$selectedSizeGb = 0.0
foreach ($sel in $selectedList) {
    $selectedSizeGb += [double]$sel.size_gb
}
$selectedSizeGb = [math]::Round($selectedSizeGb, 2)

$requiredDiskGb = 0.0
if (-not $SkipModel -and $selectedList.Count -gt 0) {
    $requiredDiskGb = [math]::Round($selectedSizeGb + $DiskHeadroomGb, 2)
}

$diskOk = ([double]$hw.free_disk_gb -ge $requiredDiskGb)
$diskError = $null
if (-not $diskOk) {
    $diskError = "Insufficient free disk space: $($hw.free_disk_gb) GB available, $requiredDiskGb GB required ($selectedSizeGb GB model(s) + $DiskHeadroomGb GB headroom). Pass -Force to override."
}

$plannedActions = New-Object System.Collections.Generic.List[string]
if ($InstallPython -and -not $prereqs.python_available) {
    $plannedActions.Add('winget install -e --id Python.Python.3.12')
}
if ($InstallOllama -and -not $prereqs.ollama_available) {
    $plannedActions.Add('winget install -e --id Ollama.Ollama')
}
if (-not $SkipModel) {
    foreach ($sel in $selectedList) {
        $plannedActions.Add("ollama pull $($sel.ollama_tag)")
    }
}
$plannedActions.Add('Write forth-agent.local.json')

$selectedTags = New-Object System.Collections.Generic.List[string]
foreach ($sel in $selectedList) {
    $selectedTags.Add([string]$sel.ollama_tag)
}

$defaultModelTag = ''
if ($selectedTags.Count -gt 0) {
    $defaultModelTag = $selectedTags[0]
}

$ollamaUrl = [string]$catalog.default_ollama_url
$localConfig = [ordered]@{
    ollama_url        = $ollamaUrl
    default_model     = $defaultModelTag
    models_installed  = @($selectedTags.ToArray())
    recommended_model = $recommendedModelId
}

if ($DryRun) {
    $dryRunPayload = [ordered]@{
        hardware             = $hw
        prerequisites        = $prereqs
        recommended_model    = $recommendedModelId
        compatible_models    = @($compatList.ToArray())
        selected_models      = @($selectedList.ToArray())
        selected_size_gb     = $selectedSizeGb
        required_disk_gb     = $requiredDiskGb
        disk_ok              = $diskOk
        disk_error           = $diskError
        force                = [bool]$Force
        planned_actions      = @($plannedActions.ToArray())
        local_config_preview = $localConfig
    }
    $jsonOut = $dryRunPayload | ConvertTo-Json -Depth 6
    [Console]::Out.WriteLine($jsonOut)
    if (-not $diskOk -and -not $Force) {
        exit 2
    }
    exit 0
}

Write-Host '=== Agent Manager Guided Setup ==='
Write-Host ("Hardware: GPU={0} ({1} GB VRAM [{2}]), RAM={3} GB [{4}], Free Disk={5} GB [{6}]" -f `
    $hw.gpu_name, $hw.vram_gb, $hw.vram_source, $hw.ram_gb, $hw.ram_source, $hw.free_disk_gb, $hw.disk_source)
Write-Host ("Prerequisites: Python={0} ({1}), Ollama={2}, winget={3}, forth.exe={4}" -f `
    $prereqs.python_available, $(if ($prereqs.python_version) { $prereqs.python_version } else { 'missing' }), `
    $prereqs.ollama_available, $prereqs.winget_available, $prereqs.forth_exe_available)
Write-Host ("Recommended model: {0} | Compatible: {1}" -f $recommendedModelId, ($compatList.ToArray() -join ', '))
if ($SkipModel) {
    Write-Host 'Selected models: none (-SkipModel)'
} else {
    Write-Host ("Selected models: {0} (total {1} GB, required disk {2} GB)" -f `
        ($selectedTags.ToArray() -join ', '), $selectedSizeGb, $requiredDiskGb)
}
Write-Host 'Note: Forth64 + Ollama needs NO Python. Manager (manager/) needs Python 3.11+.'

if (-not $diskOk -and -not $Force) {
    [Console]::Error.WriteLine($diskError)
    exit 2
}

if ($InstallPython) {
    if ($prereqs.python_available) {
        Write-Host "Python is already installed ($($prereqs.python_command), $($prereqs.python_version))."
    } elseif (-not $prereqs.winget_available) {
        [Console]::Error.WriteLine('winget is not available. Install Python 3.11+ manually from https://www.python.org/downloads/')
        exit 1
    } else {
        if (Confirm-Action -Prompt 'Install Python 3.12 via winget (winget install -e --id Python.Python.3.12)?' -AutoYes:([bool]$Yes)) {
            & winget install -e --id Python.Python.3.12
            if ($LASTEXITCODE -ne 0) {
                [Console]::Error.WriteLine("winget install Python.Python.3.12 exited with code $LASTEXITCODE")
                exit 1
            }
        } else {
            Write-Host 'Skipped Python installation.'
        }
    }
}

if ($InstallOllama) {
    if ($prereqs.ollama_available) {
        Write-Host "Ollama is already installed ($($prereqs.ollama_path))."
    } elseif (-not $prereqs.winget_available) {
        [Console]::Error.WriteLine('winget is not available. Install Ollama manually from https://ollama.com')
        exit 1
    } else {
        if (Confirm-Action -Prompt 'Install Ollama via winget (winget install -e --id Ollama.Ollama)?' -AutoYes:([bool]$Yes)) {
            & winget install -e --id Ollama.Ollama
            if ($LASTEXITCODE -ne 0) {
                [Console]::Error.WriteLine("winget install Ollama.Ollama exited with code $LASTEXITCODE")
                exit 1
            }
            $prereqs = Get-PrerequisiteInfo -ExpectedForthExe $ForthExePath
        } else {
            Write-Host 'Skipped Ollama installation.'
        }
    }
}

$pulledTags = New-Object System.Collections.Generic.List[string]
if (-not $SkipModel -and $selectedList.Count -gt 0) {
    if (-not $prereqs.ollama_available) {
        Write-Warning 'Ollama is not on PATH. Re-run with -InstallOllama or install from https://ollama.com before pulling models.'
    } else {
        foreach ($sel in $selectedList) {
            $tag = [string]$sel.ollama_tag
            if (Confirm-Action -Prompt "Pull Ollama model '$tag' (~$($sel.size_gb) GB)?" -AutoYes:([bool]$Yes)) {
                & ollama pull $tag
                if ($LASTEXITCODE -ne 0) {
                    [Console]::Error.WriteLine("ollama pull $tag exited with code $LASTEXITCODE")
                    exit 1
                }
                $pulledTags.Add($tag)
            } else {
                Write-Host "Skipped pulling $tag."
            }
        }
    }
}

$localConfig.models_installed = @($pulledTags.ToArray())
if ($pulledTags.Count -gt 0) {
    $localConfig.default_model = $pulledTags[0]
}
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$localConfigJson = $localConfig | ConvertTo-Json -Depth 6
[System.IO.File]::WriteAllText($LocalConfigPath, $localConfigJson + "`n", $utf8NoBom)
Write-Host "Wrote local config: $LocalConfigPath"

Write-Host ''
Write-Host 'Set these environment variables before running forth.exe agent:'
Write-Host "  `$env:LLAMA_SERVER_URL = '$ollamaUrl'"
if (-not [string]::IsNullOrWhiteSpace($defaultModelTag)) {
    Write-Host "  `$env:LLAMA_SERVER_MODEL = '$defaultModelTag'"
} else {
    Write-Host "  `$env:LLAMA_SERVER_MODEL = '<ollama_model_tag>'"
}

if ($prereqs.forth_exe_available) {
    Write-Host ''
    Write-Host 'Running Forth64 smoke check (2 3 + .)...'
    Push-Location $ForthDir
    try {
        $forthOut = ('2 3 + .' | & $ForthExePath) 2>&1
        Write-Host ($forthOut -join "`n")
    } finally {
        Pop-Location
    }
}

if ($pulledTags.Count -gt 0 -and $prereqs.ollama_available) {
    Write-Host ''
    Write-Host 'Installed Ollama models:'
    & ollama list
}

exit 0
