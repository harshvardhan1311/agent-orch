$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
    $Py = if (Test-Path ".venv\Scripts\python.exe") { ".\.venv\Scripts\python.exe" } else { "python" }
    Write-Host "[check] Running compileall..."
    & $Py -m compileall -q . -x "(\.git|\.venv|\.orch|node_modules|archive|workflow-react)"
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    $env:ORCH_FAKE = "1"
    Write-Host "[check] Running fast tier (pytest -m unit)..."
    & $Py -m pytest -m unit -q --durations=10 -W error::pytest.PytestUnhandledThreadExceptionWarning
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
