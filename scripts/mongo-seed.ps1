param(
    [string]$MongoUri = $env:MAS_MONGO_URI,
    [string]$Database = $env:MAS_MONGO_DATABASE,
    [string]$PythonPath = ""
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot

if (-not $MongoUri) {
    $MongoUri = "mongodb://localhost:27018/?replicaSet=rs0&directConnection=true"
}
if (-not $Database) {
    $Database = "intent_platform"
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
$env:PYTHONPATH = Join-Path $RepositoryRoot "apps\backend\src"
try {
    & $PythonPath -m intent_platform.storage.mongo_seed `
        --uri $MongoUri `
        --database $Database
    if ($LASTEXITCODE -ne 0) {
        throw "Mongo seed failed with exit code $LASTEXITCODE."
    }
    & $PythonPath -m intent_platform.storage.migrate_scenario_storage `
        --uri $MongoUri `
        --database $Database
    if ($LASTEXITCODE -ne 0) {
        throw "Scenario migration needs remediation or failed with exit code $LASTEXITCODE."
    }
    & $PythonPath -m intent_platform.storage.scenario_seed `
        --uri $MongoUri `
        --database $Database
    if ($LASTEXITCODE -ne 0) {
        throw "Scenario seed failed with exit code $LASTEXITCODE."
    }
}
finally {
    $env:PYTHONPATH = $PreviousPythonPath
}
