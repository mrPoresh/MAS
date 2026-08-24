param(
    [string]$PythonPath = "",
    [string]$CandidateJsonl = "",
    [string]$ReportJson = ""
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
$env:PYTHONPATH = Join-Path $RepositoryRoot "apps\backend\src"
$Arguments = @(
    "-m",
    "intent_platform.evaluation",
    "--suite-dir",
    (Join-Path $RepositoryRoot "evals\p6")
)
if ($CandidateJsonl) {
    $Arguments += @("--candidate-jsonl", $CandidateJsonl)
}
if ($ReportJson) {
    $Arguments += @("--report-json", $ReportJson)
}

try {
    & $PythonPath @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Frozen evaluation failed with exit code $LASTEXITCODE."
    }
}
finally {
    $env:PYTHONPATH = $PreviousPythonPath
}
