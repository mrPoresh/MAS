param(
    [switch]$PurgeData
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot
$ComposeFile = Join-Path $RepositoryRoot "infra\observability\compose.yaml"

$Arguments = @('compose', '-f', $ComposeFile, 'down', '--remove-orphans')
if ($PurgeData) {
    $Arguments += '--volumes'
}
& docker @Arguments
if ($LASTEXITCODE -ne 0) {
    throw "Unable to stop the observability profile."
}

if ($PurgeData) {
    Write-Host "Observability containers and named data volumes were removed. Local application log files were preserved."
}
else {
    Write-Host "Observability containers stopped; named data volumes and local log files were preserved."
}
