param(
    [string]$ComposeFile = ""
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot
if (-not $ComposeFile) {
    $ComposeFile = Join-Path $RepositoryRoot "infra\compose.yaml"
}

& docker compose -f $ComposeFile exec -T mongo `
    mongosh --quiet `
    "mongodb://localhost:27017/admin?directConnection=true" `
    --file /opt/mas-mongo/smoke.js

if ($LASTEXITCODE -ne 0) {
    throw "MongoDB smoke check failed with exit code $LASTEXITCODE."
}
