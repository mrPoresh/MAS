param(
    [string]$ComposeFile = ""
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot
if (-not $ComposeFile) {
    $ComposeFile = Join-Path $RepositoryRoot "infra\compose.yaml"
}

function Invoke-Compose {
    param([string[]]$Arguments)

    & docker compose -f $ComposeFile @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "docker compose $($Arguments -join ' ') failed with exit code $LASTEXITCODE."
    }
}

Invoke-Compose -Arguments @("up", "-d", "mongo")
Invoke-Compose -Arguments @("run", "--rm", "mongo-init")
Invoke-Compose -Arguments @("run", "--rm", "--no-deps", "mongo-bootstrap")

Write-Host "MongoDB replica set and indexes are ready."
