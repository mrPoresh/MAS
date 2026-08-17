param(
    [string]$PythonPath = ""
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot

if (-not $PythonPath) {
    $PythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if (-not $PythonCommand) {
        throw "Python was not found. Pass -PythonPath with a Python 3.12+ executable."
    }
    $PythonPath = $PythonCommand.Source
}

$PreviousPythonPath = $env:PYTHONPATH
$env:PYTHONPATH = Join-Path $RepositoryRoot "apps\backend\src"
try {
    & $PythonPath -m unittest discover `
        -s (Join-Path $RepositoryRoot "tests") `
        -t $RepositoryRoot `
        -p "test_*.py" `
        -v
    if ($LASTEXITCODE -ne 0) {
        throw "Verification failed with exit code $LASTEXITCODE."
    }
}
finally {
    $env:PYTHONPATH = $PreviousPythonPath
}
