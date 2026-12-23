<#
.SYNOPSIS
    Decrypt and import PC-01 credential bundle onto PC-02 (C:\TY_JARVIS).
.DESCRIPTION
    Decrypts jarvis_pc02_bundle.enc created on PC-01, writes credentials.json and token.json,
    merges shared API keys/models into C:\TY_JARVIS\.env while preserving DEVICE_NAME=PC-02,
    runs status_reporter.py ping, and starts the PC-02 scheduled tasks.
#>
param(
    [string]$BundlePath = "E:\TY_JARVIS\jarvis_pc02_bundle.enc"
)

$ErrorActionPreference = "Stop"
$ProjectDir = "E:\TY_JARVIS"
$Utf8NoBom  = New-Object System.Text.UTF8Encoding($false)

$rawB64 = $null
$usedFile = $null
$candidates = @(
    $BundlePath,
    (Join-Path ([Environment]::GetFolderPath("Desktop")) "jarvis_pc02_bundle.enc"),
    (Join-Path $env:USERPROFILE "Downloads\jarvis_pc02_bundle.enc")
)
foreach ($c in $candidates) {
    if ($c -and (Test-Path $c)) {
        $usedFile = $c
        break
    }
}

if ($usedFile) {
    Write-Host "Reading bundle file: $usedFile"
    $rawB64 = ([System.IO.File]::ReadAllText($usedFile, [System.Text.Encoding]::ASCII)) -replace "\s+", ""
} else {
    Write-Host "No jarvis_pc02_bundle.enc found in C:\TY_JARVIS\, Desktop, or Downloads."
    $inputVal = (Read-Host "Enter full path to .enc file, OR paste the encrypted Base64 string directly").Trim().Trim('"')
    if ($inputVal -and (Test-Path $inputVal)) {
        $usedFile = $inputVal
        $rawB64 = ([System.IO.File]::ReadAllText($usedFile, [System.Text.Encoding]::ASCII)) -replace "\s+", ""
    } else {
        $rawB64 = $inputVal -replace "\s+", ""
    }
}

$blob = [Convert]::FromBase64String($rawB64)
if ($blob.Length -lt 80) {
    throw "Bundle file is corrupted or too short."
}

$secPass = Read-Host -AsSecureString "Enter transfer passphrase"
$bstr    = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secPass)
try {
    $passPlain = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
} finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
}
$passBytes = $Utf8NoBom.GetBytes($passPlain)

$salt = New-Object byte[] 16
$iv   = New-Object byte[] 16
$mac  = New-Object byte[] 32
$ct   = New-Object byte[] ($blob.Length - 64)
[Buffer]::BlockCopy($blob, 0,  $salt, 0, 16)
[Buffer]::BlockCopy($blob, 16, $iv,   0, 16)
[Buffer]::BlockCopy($blob, 32, $mac,  0, 32)
[Buffer]::BlockCopy($blob, 64, $ct,   0, $ct.Length)

$kdf = New-Object System.Security.Cryptography.Rfc2898DeriveBytes($passBytes, $salt, 100000)
$keyMaterial = $kdf.GetBytes(64)
$kdf.Dispose()

$aesKey  = New-Object byte[] 32
$hmacKey = New-Object byte[] 32
[Buffer]::BlockCopy($keyMaterial, 0,  $aesKey,  0, 32)
[Buffer]::BlockCopy($keyMaterial, 32, $hmacKey, 0, 32)

# Verify HMAC-SHA256 over salt || iv || ciphertext
$macInput = New-Object byte[] (32 + $ct.Length)
[Buffer]::BlockCopy($salt, 0, $macInput, 0,  16)
[Buffer]::BlockCopy($iv,   0, $macInput, 16, 16)
[Buffer]::BlockCopy($ct,   0, $macInput, 32, $ct.Length)

$hmac = New-Object System.Security.Cryptography.HMACSHA256(,$hmacKey)
$calcMac = $hmac.ComputeHash($macInput)
$hmac.Dispose()

$diff = 0
for ($i = 0; $i -lt 32; $i++) {
    $diff = $diff -bor ($mac[$i] -bxor $calcMac[$i])
}
if ($diff -ne 0) {
    throw "Decryption failed: wrong passphrase or corrupted bundle."
}

$aes = [System.Security.Cryptography.Aes]::Create()
$aes.Mode    = [System.Security.Cryptography.CipherMode]::CBC
$aes.Padding = [System.Security.Cryptography.PaddingMode]::PKCS7
$aes.Key     = $aesKey
$aes.IV      = $iv
try {
    $dec = $aes.CreateDecryptor()
    $plainBytes = $dec.TransformFinalBlock($ct, 0, $ct.Length)
} finally {
    $aes.Dispose()
}

$data = $Utf8NoBom.GetString($plainBytes) | ConvertFrom-Json

# 1. Write credentials.json & token.json
if ($data.credentials_json) {
    [System.IO.File]::WriteAllText((Join-Path $ProjectDir "credentials.json"), [string]$data.credentials_json, $Utf8NoBom)
    Write-Host "[OK] Wrote C:\TY_JARVIS\credentials.json"
} else {
    Write-Warning "Bundle did not contain credentials.json"
}

if ($data.token_json) {
    [System.IO.File]::WriteAllText((Join-Path $ProjectDir "token.json"), [string]$data.token_json, $Utf8NoBom)
    Write-Host "[OK] Wrote C:\TY_JARVIS\token.json"
} else {
    Write-Warning "Bundle did not contain token.json"
}

# 2. Merge allowlisted .env keys while keeping PC-02 identity
$allowedKeys = @(
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "JARVIS_GEMINI_MODEL",
    "JARVIS_OPENAI_MODEL",
    "JARVIS_OPENAI_CODEX_FALLBACK_MODEL",
    "JARVIS_EXEC_MODE",
    "JARVIS_AGY_TO_CODEX",
    "JARVIS_CODEX_API_FALLBACK"
)

$envPath = Join-Path $ProjectDir ".env"
$lines = New-Object System.Collections.Generic.List[string]
if (Test-Path $envPath) {
    foreach ($ln in [System.IO.File]::ReadAllLines($envPath, $Utf8NoBom)) {
        $lines.Add($ln)
    }
}

function Set-EnvKey([System.Collections.Generic.List[string]]$LineList, [string]$Key, [string]$Val) {
    $pattern = "^\s*" + [regex]::Escape($Key) + "\s*="
    $formatted = "$Key=$Val"
    for ($idx = 0; $idx -lt $LineList.Count; $idx++) {
        if ($LineList[$idx] -match $pattern) {
            $LineList[$idx] = $formatted
            return
        }
    }
    $LineList.Add($formatted)
}

if ($data.env) {
    foreach ($k in $allowedKeys) {
        $prop = $data.env.PSObject.Properties[$k]
        if ($null -ne $prop -and $null -ne $prop.Value -and ([string]$prop.Value).Length -gt 0) {
            Set-EnvKey $lines $k ([string]$prop.Value)
            Write-Host "[OK] Updated .env key: $k"
        }
    }
}

Set-EnvKey $lines "DEVICE_NAME" "PC-02"
Set-EnvKey $lines "STATUS_LIST_NAME" "JARVIS_STATUS"
Set-EnvKey $lines "HEARTBEAT_INTERVAL_SEC" "300"

[System.IO.File]::WriteAllLines($envPath, $lines, $Utf8NoBom)
Write-Host "[OK] Saved C:\TY_JARVIS\.env (DEVICE_NAME=PC-02 preserved)"

# 3. Verify heartbeat & start scheduled tasks
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$Reporter  = Join-Path $ProjectDir "status_reporter.py"
if ((Test-Path (Join-Path $ProjectDir "token.json")) -and (Test-Path $PythonExe)) {
    Write-Host "`nRunning heartbeat verification (status_reporter.py ping)..."
    & $PythonExe $Reporter ping
    if ($LASTEXITCODE -eq 0) {
        Start-ScheduledTask -TaskName "TY-JARVIS-Worker" -ErrorAction SilentlyContinue
        Start-ScheduledTask -TaskName "TY-JARVIS-Heartbeat" -ErrorAction SilentlyContinue
        Get-ScheduledTask -TaskName "TY-JARVIS-Worker","TY-JARVIS-Heartbeat" |
            Select-Object TaskName, State | Format-Table -AutoSize
    }
}

if ($usedFile) {
    $ans = Read-Host "Delete temporary bundle '$usedFile'? (Y/n)"
    if ($ans -eq "" -or $ans -match "^[Yy]") {
        Remove-Item -LiteralPath $usedFile -Force
        Write-Host "[OK] Deleted temporary bundle file."
    }
}
