#Requires -Version 5.1
<#
.SYNOPSIS
  gemini-subagent Windows installer (Cloud-Only Mode).
.DESCRIPTION
  Sets up Python >= 3.11 virtual environment, installs gemini-subagent, and checks
  installed browsers (Google Chrome default, Ego Lite recommended, plus Edge/Brave/CDP).
  Note: The Desktop channel requires macOS + Gemini.app; Windows runs Cloud channel +
  Unified Router + MCP/CLI cleanly.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VenvDir = if ($env:GEMINI_SUBAGENT_VENV_DIR) { $env:GEMINI_SUBAGENT_VENV_DIR } else { Join-Path $ScriptDir ".venv" }
$Extras = if ($null -ne $env:GEMINI_SUBAGENT_EXTRAS) { $env:GEMINI_SUBAGENT_EXTRAS } else { "http2" }

function Write-Info([string]$Msg) {
    Write-Host "[gemini-subagent] $Msg"
}

function Write-WarnMsg([string]$Msg) {
    Write-Warning "[gemini-subagent] $Msg"
}

function Find-Python311 {
    $candidates = @()
    if ($env:GEMINI_SUBAGENT_PYTHON) { $candidates += ,@($env:GEMINI_SUBAGENT_PYTHON) }
    $candidates += ,@("py", "-3.13")
    $candidates += ,@("py", "-3.12")
    $candidates += ,@("py", "-3.11")
    $candidates += ,@("python")
    $candidates += ,@("python3")

    foreach ($cand in $candidates) {
        $exe = $cand[0]
        $prefixArgs = if ($cand.Count -gt 1) { $cand[1..($cand.Count - 1)] } else { @() }
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) {
            continue
        }
        try {
            & $exe @prefixArgs -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                return ,$cand
            }
        } catch {
            continue
        }
    }
    return $null
}

Write-Info "Windows detected: installing Cloud channel + Unified Router + MCP/CLI (Desktop channel requires macOS + Gemini.app)."

$pyCmd = Find-Python311
if ($null -eq $pyCmd) {
    Write-Error "Python >= 3.11 is required. Install via 'winget install --id Python.Python.3.12 -e' or https://www.python.org/downloads/ and re-run."
    exit 1
}

$pyExe = $pyCmd[0]
$pyPrefix = if ($pyCmd.Count -gt 1) { $pyCmd[1..($pyCmd.Count - 1)] } else { @() }
Write-Info "Using Python: $($pyCmd -join ' ')"

if (-not (Test-Path $VenvDir)) {
    Write-Info "Creating virtual environment at $VenvDir"
    & $pyExe @pyPrefix -m venv $VenvDir
} else {
    Write-Info "Reusing existing virtual environment at $VenvDir"
}

$venvPy = Join-Path $VenvDir "Scripts\python.exe"
$venvPip = Join-Path $VenvDir "Scripts\pip.exe"
$subagentExe = Join-Path $VenvDir "Scripts\gemini-subagent.exe"
$targetSpec = if ($Extras -ne "") { "${ScriptDir}[${Extras}]" } else { $ScriptDir }

Write-Info "Installing gemini-subagent ($targetSpec)"
& $venvPip install --editable $targetSpec
if ($LASTEXITCODE -ne 0) {
    Write-WarnMsg "Editable install with extras failed; retrying core editable install."
    & $venvPip install --no-build-isolation --no-deps --editable $ScriptDir
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to install gemini-subagent into $VenvDir."
        exit 1
    }
}

$configDir = Join-Path $HOME ".config\gemini-subagent"
New-Item -ItemType Directory -Force -Path $configDir | Out-Null

Write-Info "Checking browser environment (Google Chrome default, Ego Lite recommended)..."
if (Test-Path $subagentExe) {
    & $subagentExe login --detect-only
} else {
    & $venvPy -m gemini_subagent.router.cli login --detect-only
}

Write-Info "Installation complete."
Write-Info "Add '$(Join-Path $VenvDir 'Scripts')' to your PATH, then run:"
Write-Info "  1) gemini-subagent login --launch-chrome-cdp   (or: gemini-subagent login --clipboard)"
Write-Info "  2) gemini-subagent doctor"
