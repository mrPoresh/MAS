param(
    [string]$ComposeFile = "",
    [string]$IndexManifest = ""
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = Split-Path -Parent $PSScriptRoot

if (-not $ComposeFile) {
    $ComposeFile = Join-Path $RepositoryRoot "infra\compose.yaml"
}
if (-not $IndexManifest) {
    $IndexManifest = Join-Path $RepositoryRoot "infra\mongo\index-manifest.json"
}

$DockerCommand = Get-Command docker -ErrorAction SilentlyContinue
if (-not $DockerCommand) {
    throw "Docker was not found. Install Docker Desktop with Docker Compose v2."
}

& $DockerCommand.Source compose -f $ComposeFile config --quiet
if ($LASTEXITCODE -ne 0) {
    throw "Docker Compose configuration validation failed with exit code $LASTEXITCODE."
}

$Manifest = Get-Content -LiteralPath $IndexManifest -Raw | ConvertFrom-Json
foreach ($CollectionProperty in $Manifest.PSObject.Properties) {
    $SeenNames = @{}
    $HasTenantUniqueIndex = $false

    foreach ($IndexSpec in $CollectionProperty.Value) {
        $IndexName = [string]$IndexSpec.options.name
        if (-not $IndexName) {
            throw "Collection '$($CollectionProperty.Name)' contains an unnamed index."
        }
        if ($SeenNames.ContainsKey($IndexName)) {
            throw "Collection '$($CollectionProperty.Name)' repeats index '$IndexName'."
        }
        $SeenNames[$IndexName] = $true

        $KeyNames = @($IndexSpec.key.PSObject.Properties.Name)
        if ($IndexSpec.options.unique -eq $true) {
            if ($KeyNames.Count -eq 0 -or $KeyNames[0] -ne "tenant_id") {
                throw "Unique index '$IndexName' must start with tenant_id."
            }
            $HasTenantUniqueIndex = $true
        }
    }

    if (-not $HasTenantUniqueIndex) {
        throw "Collection '$($CollectionProperty.Name)' needs a tenant-scoped unique identity index."
    }
}

Write-Host "MongoDB Compose configuration and index manifest are valid."
