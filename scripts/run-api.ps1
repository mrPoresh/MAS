param(
    [string]$PythonPath = "",
    [string]$EnvironmentFile = "",
    [string]$BindHost = "127.0.0.1",
    [ValidateRange(1, 65535)]
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot

if (-not $EnvironmentFile) {
    $EnvironmentFile = Join-Path $RepositoryRoot ".env"
}
if (-not (Test-Path -LiteralPath $EnvironmentFile -PathType Leaf)) {
    throw "Environment file was not found: $EnvironmentFile"
}

if (-not $PythonPath) {
    $LocalPython = Join-Path $RepositoryRoot ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $LocalPython) {
        $PythonPath = $LocalPython
    }
    else {
        $PythonCommand = Get-Command python -ErrorAction SilentlyContinue
        if (-not $PythonCommand) {
            throw "Python was not found. Pass -PythonPath with a Python 3.12+ executable."
        }
        $PythonPath = $PythonCommand.Source
    }
}

$PreviousPythonPath = $env:PYTHONPATH
$PreviousLocation = Get-Location
$env:PYTHONPATH = Join-Path $RepositoryRoot "apps\backend\src"
try {
    Set-Location -LiteralPath $RepositoryRoot
    & $PythonPath -m uvicorn `
        intent_platform.api.runtime:create_runtime_app `
        --factory `
        --env-file $EnvironmentFile `
        --host $BindHost `
        --port $Port
    if ($LASTEXITCODE -ne 0) {
        throw "API runtime failed with exit code $LASTEXITCODE."
    }
}
finally {
    Set-Location -LiteralPath $PreviousLocation
    $env:PYTHONPATH = $PreviousPythonPath
}
