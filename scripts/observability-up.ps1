param(
    [switch]$SkipPull
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot
$ComposeFile = Join-Path $RepositoryRoot "infra\observability\compose.yaml"
$LogsDirectory = Join-Path $RepositoryRoot "logs"

function Get-LocalPort([string]$Name, [int]$Default) {
    $Raw = [Environment]::GetEnvironmentVariable($Name)
    if ([string]::IsNullOrWhiteSpace($Raw)) {
        return $Default
    }
    $Parsed = 0
    if (-not [int]::TryParse($Raw, [ref]$Parsed) -or $Parsed -lt 1 -or $Parsed -gt 65535) {
        throw "$Name must be an integer from 1 through 65535."
    }
    return $Parsed
}

$SmokePorts = @{
    CollectorPort       = Get-LocalPort "MAS_OTLP_HTTP_PORT" 4318
    CollectorHealthPort = Get-LocalPort "MAS_OTEL_HEALTH_PORT" 13133
    LokiPort            = Get-LocalPort "MAS_LOKI_PORT" 3100
    TempoPort           = Get-LocalPort "MAS_TEMPO_PORT" 3200
    PrometheusPort      = Get-LocalPort "MAS_PROMETHEUS_PORT" 9090
    GrafanaPort         = Get-LocalPort "MAS_GRAFANA_PORT" 3001
}
$null = Get-LocalPort "MAS_OTLP_GRPC_PORT" 4317

if (-not (Test-Path -LiteralPath $LogsDirectory)) {
    New-Item -ItemType Directory -Path $LogsDirectory | Out-Null
}

& (Join-Path $PSScriptRoot "observability-config-check.ps1")
if (-not $SkipPull) {
    & docker compose -f $ComposeFile pull
    if ($LASTEXITCODE -ne 0) {
        throw "Unable to pull the pinned observability images."
    }
}
& docker compose -f $ComposeFile up -d
if ($LASTEXITCODE -ne 0) {
    throw "The observability profile did not start."
}

& (Join-Path $PSScriptRoot "observability-smoke.ps1") @SmokePorts
if ($LASTEXITCODE -ne 0) {
    throw "The observability profile did not pass its end-to-end smoke test."
}

$GrafanaPort = $SmokePorts.GrafanaPort
Write-Host "Grafana: http://127.0.0.1:$GrafanaPort"
