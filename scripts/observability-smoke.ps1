param(
    [ValidateRange(1, 65535)]
    [int]$CollectorPort = 4318,
    [ValidateRange(1, 65535)]
    [int]$CollectorHealthPort = 13133,
    [ValidateRange(1, 65535)]
    [int]$LokiPort = 3100,
    [ValidateRange(1, 65535)]
    [int]$TempoPort = 3200,
    [ValidateRange(1, 65535)]
    [int]$PrometheusPort = 9090,
    [ValidateRange(1, 65535)]
    [int]$GrafanaPort = 3001
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot
$ComposeFile = Join-Path $RepositoryRoot "infra\observability\compose.yaml"
$LogsDirectory = Join-Path $RepositoryRoot "logs"
$SmokeJsonLog = Join-Path $LogsDirectory "observability-smoke.jsonl"

function Assert-Ready([string]$Name, [string]$Uri) {
    for ($Attempt = 0; $Attempt -lt 40; $Attempt += 1) {
        try {
            Invoke-RestMethod -Method Get -Uri $Uri -TimeoutSec 2 | Out-Null
            return
        }
        catch {
            Start-Sleep -Milliseconds 500
        }
    }
    throw "$Name readiness check failed."
}

Assert-Ready "Collector" "http://127.0.0.1:$CollectorHealthPort/"
Assert-Ready "Loki" "http://127.0.0.1:$LokiPort/ready"
Assert-Ready "Tempo" "http://127.0.0.1:$TempoPort/ready"
Assert-Ready "Prometheus" "http://127.0.0.1:$PrometheusPort/-/ready"
Assert-Ready "Grafana" "http://127.0.0.1:$GrafanaPort/api/health"

$Dashboard = Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:$GrafanaPort/api/dashboards/uid/intent-platform-p6-flow" -TimeoutSec 5
if ($Dashboard.dashboard.uid -ne 'intent-platform-p6-flow') {
    throw "The provisioned P6 Grafana dashboard is unavailable."
}
$ExpectedFilters = @('service', 'tenant_id', 'trace_id', 'run_id', 'turn_id', 'conversation_id', 'stage', 'status', 'attempt', 'command_id', 'receipt_id')
$ActualFilters = @($Dashboard.dashboard.templating.list | ForEach-Object { $_.name })
foreach ($ExpectedFilter in $ExpectedFilters) {
    if ($ActualFilters -notcontains $ExpectedFilter) {
        throw "The provisioned P6 Grafana dashboard is incomplete."
    }
}

$TraceId = [Guid]::NewGuid().ToString('N')
$SpanId = $TraceId.Substring(0, 16)
$RunId = "smoke-$($TraceId.Substring(0, 12))"
$EndNano = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() * 1000000
$StartNano = $EndNano - 1000000
$EndSeconds = [double]$EndNano / 1000000000
$MetricSentinel = [Convert]::ToInt32($TraceId.Substring(0, 6), 16) + 1000
$UsageSentinel = [Convert]::ToInt32($TraceId.Substring(6, 4), 16) + 100
$FileEventMillis = [DateTimeOffset]::UtcNow.AddMinutes(-2).ToUnixTimeMilliseconds()
$FileEventNano = $FileEventMillis * 1000000
$FileEventTimestamp = [DateTimeOffset]::FromUnixTimeMilliseconds($FileEventMillis).ToString(
    "yyyy-MM-ddTHH:mm:ss.ffffffZ",
    [Globalization.CultureInfo]::InvariantCulture
)
$Resource = @{
    attributes = @(
        @{ key = 'service.name'; value = @{ stringValue = 'intent-platform-smoke' } },
        @{ key = 'service.namespace'; value = @{ stringValue = 'intent-platform' } },
        @{ key = 'deployment.environment.name'; value = @{ stringValue = 'local' } }
    )
}
$Attributes = @(
    @{ key = 'stage'; value = @{ stringValue = 'observability_smoke' } },
    @{ key = 'status'; value = @{ stringValue = 'completed' } },
    @{ key = 'run.id'; value = @{ stringValue = $RunId } }
)
$SafeLine = @{
    schema_version = '1.1'
    timestamp = $FileEventTimestamp
    severity = 'INFO'
    service = 'smoke'
    environment = 'local'
    event = 'observability.file_smoke'
    stage = 'observability_smoke'
    status = 'completed'
    duration_ms = 1
    sequence = 1
    ordering_epoch = 1
    ordering_lane = $TraceId
    lane_sequence = 1
    order_key = "00000000000000000001/$TraceId/00000000000000000001"
    trace_id = $TraceId
    span_id = $SpanId
    run_id = $RunId
} | ConvertTo-Json -Compress

if (-not (Test-Path -LiteralPath $LogsDirectory)) {
    New-Item -ItemType Directory -Path $LogsDirectory | Out-Null
}
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[IO.File]::AppendAllText($SmokeJsonLog, $SafeLine + [Environment]::NewLine, $Utf8NoBom)

$TracesPayload = @{
    resourceSpans = @(@{
        resource = $Resource
        scopeSpans = @(@{
            scope = @{ name = 'intent-platform.smoke'; version = '1.0' }
            spans = @(@{
                traceId = $TraceId
                spanId = $SpanId
                name = 'observability.smoke'
                kind = 1
                startTimeUnixNano = [string]$StartNano
                endTimeUnixNano = [string]$EndNano
                attributes = $Attributes
                status = @{ code = 1 }
            })
        })
    })
} | ConvertTo-Json -Depth 12 -Compress

$MetricsPayload = @{
    resourceMetrics = @(@{
        resource = $Resource
        scopeMetrics = @(@{
            scope = @{ name = 'intent-platform.smoke'; version = '1.0' }
            metrics = @(
                @{
                    name = 'flow.stage.duration.milliseconds'
                    unit = 'ms'
                    gauge = @{ dataPoints = @(@{
                        timeUnixNano = [string]$EndNano
                        asDouble = [double]$MetricSentinel
                        attributes = @(
                            @{ key = 'stage'; value = @{ stringValue = 'observability_smoke' } },
                            @{ key = 'status'; value = @{ stringValue = 'completed' } }
                        )
                    }) }
                },
                @{
                    name = 'flow.usage'
                    unit = '1'
                    sum = @{
                        aggregationTemporality = 2
                        isMonotonic = $true
                        dataPoints = @(@{
                            startTimeUnixNano = [string]$StartNano
                            timeUnixNano = [string]$EndNano
                            asInt = [string]$UsageSentinel
                            attributes = @(
                                @{ key = 'stage'; value = @{ stringValue = 'observability_smoke' } },
                                @{ key = 'status'; value = @{ stringValue = 'completed' } },
                                @{ key = 'usage_kind'; value = @{ stringValue = 'input_tokens' } }
                            )
                        })
                    }
                }
            )
        })
    })
} | ConvertTo-Json -Depth 12 -Compress

$Headers = @{ 'Content-Type' = 'application/json' }
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$CollectorPort/v1/traces" -Headers $Headers -Body $TracesPayload -TimeoutSec 5 | Out-Null
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:$CollectorPort/v1/metrics" -Headers $Headers -Body $MetricsPayload -TimeoutSec 5 | Out-Null

$LokiQuery = [Uri]::EscapeDataString('{service_name="intent-platform-smoke-file"} |= "' + $RunId + '"')
$MetricQuery = [Uri]::EscapeDataString('mas_flow_stage_duration_milliseconds{service_name="intent-platform-smoke",stage="observability_smoke"}')
$UsageQuery = [Uri]::EscapeDataString('mas_flow_usage_total{service_name="intent-platform-smoke",stage="observability_smoke",usage_kind="input_tokens"}')
$FoundLogs = $false
$FoundTrace = $false
$FoundMetric = $false
$FoundUsage = $false
for ($Attempt = 0; $Attempt -lt 40; $Attempt += 1) {
    Start-Sleep -Milliseconds 500
    try {
        $Logs = Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:$LokiPort/loki/api/v1/query_range?query=$LokiQuery" -TimeoutSec 5
        $LogEntries = @()
        foreach ($Stream in @($Logs.data.result)) {
            foreach ($Value in @($Stream.values)) {
                $LogEntries += ,$Value
            }
        }
        $FoundLogs = $LogEntries.Count -eq 1 -and
            [string]$LogEntries[0][0] -eq [string]$FileEventNano
    }
    catch { $FoundLogs = $false }
    try {
        Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:$TempoPort/api/traces/$TraceId" -TimeoutSec 5 | Out-Null
        $FoundTrace = $true
    }
    catch { $FoundTrace = $false }
    try {
        $Metric = Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:$PrometheusPort/api/v1/query?query=$MetricQuery" -TimeoutSec 5
        $FoundMetric = @($Metric.data.result | Where-Object {
            $_.metric.service_name -eq 'intent-platform-smoke' -and
            [double]$_.value[1] -eq [double]$MetricSentinel -and
            [double]$_.value[0] -ge $EndSeconds
        }).Count -gt 0
        $Usage = Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:$PrometheusPort/api/v1/query?query=$UsageQuery" -TimeoutSec 5
        $FoundUsage = @($Usage.data.result | Where-Object {
            $_.metric.service_name -eq 'intent-platform-smoke' -and
            [double]$_.value[1] -eq [double]$UsageSentinel -and
            [double]$_.value[0] -ge $EndSeconds
        }).Count -gt 0
    }
    catch {
        $FoundMetric = $false
        $FoundUsage = $false
    }
    if ($FoundLogs -and $FoundTrace -and $FoundMetric -and $FoundUsage) { break }
}

if (-not $FoundLogs) { throw "The smoke log did not reach Loki." }
if (-not $FoundTrace) { throw "The smoke span did not reach Tempo." }
if (-not $FoundMetric) { throw "The smoke metric did not reach Prometheus." }
if (-not $FoundUsage) { throw "The current cumulative smoke usage sentinel did not reach Prometheus." }

$RestartStartedSeconds = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
& docker compose -f $ComposeFile restart otel-collector | Out-Null
if ($LASTEXITCODE -ne 0) {
    throw "Collector restart failed during the file checkpoint smoke gate."
}
Assert-Ready "Collector after restart" "http://127.0.0.1:$CollectorHealthPort/"

$CheckpointTraceId = [Guid]::NewGuid().ToString('N')
$CheckpointSpanId = $CheckpointTraceId.Substring(0, 16)
$CheckpointRunId = "$RunId-checkpoint"
$CheckpointMillis = [DateTimeOffset]::UtcNow.AddMinutes(-1).ToUnixTimeMilliseconds()
$CheckpointNano = $CheckpointMillis * 1000000
$CheckpointTimestamp = [DateTimeOffset]::FromUnixTimeMilliseconds($CheckpointMillis).ToString(
    "yyyy-MM-ddTHH:mm:ss.ffffffZ",
    [Globalization.CultureInfo]::InvariantCulture
)
$CheckpointLine = @{
    schema_version = '1.1'
    timestamp = $CheckpointTimestamp
    severity = 'INFO'
    service = 'smoke'
    environment = 'local'
    event = 'observability.checkpoint_smoke'
    stage = 'observability_smoke'
    status = 'completed'
    duration_ms = 1
    sequence = 2
    ordering_epoch = 1
    ordering_lane = $CheckpointTraceId
    lane_sequence = 1
    order_key = "00000000000000000001/$CheckpointTraceId/00000000000000000001"
    trace_id = $CheckpointTraceId
    span_id = $CheckpointSpanId
    run_id = $CheckpointRunId
} | ConvertTo-Json -Compress
[IO.File]::AppendAllText(
    $SmokeJsonLog,
    $CheckpointLine + [Environment]::NewLine,
    $Utf8NoBom
)

$CheckpointLokiQuery = [Uri]::EscapeDataString(
    '{service_name="intent-platform-smoke-file"} |= "' + $CheckpointRunId + '"'
)
$ReceiverQuery = [Uri]::EscapeDataString(
    'otelcol_receiver_accepted_log_records{receiver="file_log/smoke"}'
)
$CheckpointStable = $false
$StableSince = $null
for ($Attempt = 0; $Attempt -lt 80; $Attempt += 1) {
    Start-Sleep -Milliseconds 500
    try {
        $LogsAfterRestart = Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:$LokiPort/loki/api/v1/query_range?query=$CheckpointLokiQuery" -TimeoutSec 5
        $EntriesAfterRestart = @()
        foreach ($Stream in @($LogsAfterRestart.data.result)) {
            foreach ($Value in @($Stream.values)) {
                $EntriesAfterRestart += ,$Value
            }
        }
        $CheckpointMarkerValid = $EntriesAfterRestart.Count -eq 1 -and
            [string]$EntriesAfterRestart[0][0] -eq [string]$CheckpointNano

        $ReceiverMetric = Invoke-RestMethod -Method Get -Uri "http://127.0.0.1:$PrometheusPort/api/v1/query?query=$ReceiverQuery" -TimeoutSec 5
        $ReceiverAfterRestart = @($ReceiverMetric.data.result | Where-Object {
            $_.metric.receiver -eq 'file_log/smoke' -and
            [double]$_.value[1] -eq 1.0 -and
            [double]$_.value[0] -ge [double]$RestartStartedSeconds
        }).Count -eq 1

        if ($CheckpointMarkerValid -and $ReceiverAfterRestart) {
            if ($null -eq $StableSince) {
                $StableSince = [DateTimeOffset]::UtcNow
            }
            $CheckpointStable = ([DateTimeOffset]::UtcNow - $StableSince).TotalSeconds -ge 3
        }
        else {
            $StableSince = $null
            $CheckpointStable = $false
        }
    }
    catch {
        $StableSince = $null
        $CheckpointStable = $false
    }
    if ($CheckpointStable) { break }
}
if (-not $CheckpointStable) {
    throw "Collector checkpoint did not stabilize at exactly one post-restart file record."
}

Write-Host "Observability smoke passed: trace=$TraceId run=$RunId logs=true traces=true metrics=true checkpoint=true"
