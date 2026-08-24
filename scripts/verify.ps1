param(
    [string]$PythonPath = ""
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

$PreviousPythonPath = $env:PYTHONPATH
$PreviousMasEnvironment = @{}
foreach ($Entry in Get-ChildItem Env:) {
    if ($Entry.Name.StartsWith("MAS_", [StringComparison]::OrdinalIgnoreCase)) {
        $PreviousMasEnvironment[$Entry.Name] = $Entry.Value
        [Environment]::SetEnvironmentVariable(
            $Entry.Name,
            $null,
            [EnvironmentVariableTarget]::Process
        )
    }
}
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
    foreach ($Entry in $PreviousMasEnvironment.GetEnumerator()) {
        [Environment]::SetEnvironmentVariable(
            $Entry.Key,
            [string]$Entry.Value,
            [EnvironmentVariableTarget]::Process
        )
    }
}
