$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$HooksDir = Join-Path $Root ".git\hooks"
if (-not (Test-Path $HooksDir)) {
    Write-Error ".git\hooks not found under $Root"
    exit 1
}

$HookPath = Join-Path $HooksDir "pre-push"
$HookBody = @'
#!/bin/sh
powershell.exe -NoProfile -ExecutionPolicy Bypass -File scripts/check.ps1
exit $?
'@
Set-Content -Path $HookPath -Value $HookBody -Encoding ascii -NoNewline
Write-Host "Installed optional pre-push hook at $HookPath"
