param(
    [switch]$SkipDocker
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot
$ProfileRoot = Join-Path $RepositoryRoot "infra\observability"
$ComposeFile = Join-Path $ProfileRoot "compose.yaml"

$RequiredFiles = @(
    $ComposeFile,
    (Join-Path $ProfileRoot "otel-collector.yaml"),
    (Join-Path $ProfileRoot "loki.yaml"),
    (Join-Path $ProfileRoot "tempo.yaml"),
    (Join-Path $ProfileRoot "prometheus.yaml"),
    (Join-Path $ProfileRoot "grafana\provisioning\datasources\datasources.yaml"),
    (Join-Path $ProfileRoot "grafana\dashboards\p6-flow-overview.json")
)

foreach ($Path in $RequiredFiles) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "Missing observability configuration: $Path"
    }
}

$ComposeText = Get-Content -Raw -LiteralPath $ComposeFile
if ($ComposeText -match '(?m)^\s*image:\s*\S+:latest\s*$') {
    throw "Observability images must use immutable version tags, never latest."
}
foreach ($PublishedPort in ($ComposeText -split "`r?`n" | Where-Object { $_ -match '^\s+-\s+".*:\d+"\s*$' })) {
    if ($PublishedPort -notmatch '"127\.0\.0\.1:') {
        throw "Every published observability port must bind to loopback: $PublishedPort"
    }
}
foreach ($Image in @(
    'otel/opentelemetry-collector-contrib:0.159.0',
    'grafana/loki:3.7.6',
    'grafana/tempo:3.0.3',
    'prom/prometheus:v3.14.0',
    'grafana/grafana:13.2.0'
)) {
    if ($ComposeText.IndexOf($Image, [StringComparison]::Ordinal) -lt 0) {
        throw "Pinned image is missing: $Image"
    }
}

$LokiText = Get-Content -Raw -LiteralPath (Join-Path $ProfileRoot "loki.yaml")
$TempoText = Get-Content -Raw -LiteralPath (Join-Path $ProfileRoot "tempo.yaml")
if ($LokiText.IndexOf('retention_period: 168h', [StringComparison]::Ordinal) -lt 0) {
    throw "Loki retention must stay bounded to seven days."
}
if ($TempoText.IndexOf('block_retention: 168h', [StringComparison]::Ordinal) -lt 0) {
    throw "Tempo retention must stay bounded to seven days."
}
foreach ($ForbiddenMetricLabel in @('tenant_id', 'trace_id', 'run_id', 'turn_id', 'conversation_id', 'command_id', 'receipt_id')) {
    $PrometheusText = Get-Content -Raw -LiteralPath (Join-Path $ProfileRoot "prometheus.yaml")
    if ($PrometheusText -match "(?m)^\s+$ForbiddenMetricLabel\s*:") {
        throw "High-cardinality metric label is forbidden: $ForbiddenMetricLabel"
    }
}

Get-Content -Raw -LiteralPath (Join-Path $ProfileRoot "grafana\dashboards\p6-flow-overview.json") |
    ConvertFrom-Json | Out-Null

if (-not $SkipDocker) {
    & docker compose -f $ComposeFile config --quiet
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Compose rejected the observability profile."
    }
}

Write-Host "Observability configuration is bounded, loopback-only, and internally consistent."
