<#
.SYNOPSIS
    Start the TY-JARVIS-HUB local LiteLLM proxy in the background on Windows.
.DESCRIPTION
    Loads GEMINI_API_KEY (and optional LITELLM_HOST / LITELLM_PORT / LITELLM_MASTER_KEY)
    from the local .env file without printing any secret values, then launches LiteLLM
    bound strictly to loopback (default 127.0.0.1:4000) using litellm_config.yaml.
#>
[CmdletBinding()]
param(
    [string]$BindHost = "",
    [int]$Port = 0,
    [switch]$Foreground
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ConfigPath = Join-Path $ScriptDir "litellm_config.yaml"
$EnvPath = Join-Path $ScriptDir ".env"
$WorkspaceDir = Join-Path $ScriptDir "WORKSPACE"
$LogOut = Join-Path $WorkspaceDir "litellm.log"
$LogErr = Join-Path $WorkspaceDir "litellm.err.log"
$PidFile = Join-Path $WorkspaceDir "litellm.pid"

if (-not (Test-Path $ConfigPath)) {
    throw "litellm_config.yaml not found at $ConfigPath"
}

if (-not (Test-Path $WorkspaceDir)) {
    New-Item -ItemType Directory -Path $WorkspaceDir -Force | Out-Null
}

# Load non-empty allowlisted variables from .env without echoing values
$AllowedEnvKeys = @(
    "GEMINI_API_KEY",
    "LITELLM_HOST",
    "LITELLM_PORT",
    "LITELLM_MASTER_KEY"
)
if (Test-Path $EnvPath) {
    foreach ($line in Get-Content -Path $EnvPath -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
        $idx = $trimmed.IndexOf("=")
        if ($idx -le 0) { continue }
        $key = $trimmed.Substring(0, $idx).Trim()
        if ($AllowedEnvKeys -contains $key) {
            $val = $trimmed.Substring($idx + 1).Trim().Trim('"').Trim("'")
            if ($val -and -not [Environment]::GetEnvironmentVariable($key, "Process")) {
                [Environment]::SetEnvironmentVariable($key, $val, "Process")
            }
        }
    }
}

if (-not $BindHost) {
    $BindHost = if ($env:LITELLM_HOST) { $env:LITELLM_HOST.Trim() } else { "127.0.0.1" }
}
if ($BindHost -notin @("127.0.0.1", "localhost", "::1")) {
    throw "Refusing to bind LiteLLM to non-loopback host '$BindHost'. Use 127.0.0.1 or localhost."
}

if ($Port -le 0) {
    $parsedPort = 0
    if ($env:LITELLM_PORT -and [int]::TryParse($env:LITELLM_PORT.Trim(), [ref]$parsedPort) -and $parsedPort -ge 1 -and $parsedPort -le 65535) {
        $Port = $parsedPort
    } else {
        $Port = 4000
    }
}

if (-not $env:GEMINI_API_KEY) {
    Write-Warning "GEMINI_API_KEY is not set in environment or .env; LiteLLM requests to Gemini models will fail until configured."
}

# Prevent duplicate launch if already listening on target port
$tcpCheck = $null
try {
    $tcpCheck = New-Object System.Net.Sockets.TcpClient
    $async = $tcpCheck.BeginConnect($BindHost, $Port, $null, $null)
    if ($async.AsyncWaitHandle.WaitOne(500, $false) -and $tcpCheck.Connected) {
        Write-Host "[OK] LiteLLM proxy already listening on http://${BindHost}:${Port}"
        exit 0
    }
} catch {
    # Not listening yet; proceed to start
} finally {
    if ($tcpCheck) { $tcpCheck.Dispose() }
}

# Locate litellm executable (.venv first, then PATH)
$VenvLitellm = Join-Path $ScriptDir ".venv\Scripts\litellm.exe"
$ExePath = $null
$ArgList = @("--config", $ConfigPath, "--host", $BindHost, "--port", "$Port")

if (Test-Path $VenvLitellm) {
    $ExePath = $VenvLitellm
} else {
    $Cmd = Get-Command litellm -ErrorAction SilentlyContinue
    if ($Cmd) {
        $ExePath = $Cmd.Source
    }
}

if (-not $ExePath) {
    throw "litellm executable not found. Install it in .venv with: .\.venv\Scripts\pip.exe install `"litellm[proxy]`""
}

if ($Foreground) {
    Write-Host "[INFO] Starting LiteLLM proxy in foreground on http://${BindHost}:${Port} ..."
    & $ExePath @ArgList
    exit $LASTEXITCODE
}

$proc = Start-Process `
    -FilePath $ExePath `
    -ArgumentList $ArgList `
    -WorkingDirectory $ScriptDir `
    -WindowStyle Hidden `
    -RedirectStandardOutput $LogOut `
    -RedirectStandardError $LogErr `
    -PassThru

Set-Content -Path $PidFile -Value $proc.Id -Encoding ASCII
Write-Host "[OK] LiteLLM proxy started in background (PID=$($proc.Id)) on http://${BindHost}:${Port}"
Write-Host "     Logs: $LogOut / $LogErr"
