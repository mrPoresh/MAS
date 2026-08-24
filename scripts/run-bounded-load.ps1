param(
    [string]$PythonPath = "",
    [string]$OutputPath = ""
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot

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

if (-not $OutputPath) {
    $OutputPath = Join-Path $RepositoryRoot ".local\reports\p6-recovery-load.json"
}

$PreviousPythonPath = $env:PYTHONPATH
$PreviousLocation = Get-Location
$env:PYTHONPATH = Join-Path $RepositoryRoot "apps\backend\src"
try {
    Set-Location -LiteralPath $RepositoryRoot
    & $PythonPath -m intent_platform.operations.load_suite --output $OutputPath
    if ($LASTEXITCODE -ne 0) {
        throw "P6 restart/recovery bounded-load gate failed with exit code $LASTEXITCODE."
    }
}
finally {
    Set-Location -LiteralPath $PreviousLocation
    $env:PYTHONPATH = $PreviousPythonPath
}
