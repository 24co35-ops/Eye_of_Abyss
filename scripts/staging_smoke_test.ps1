<#
.SYNOPSIS
Staging smoke check for Eye of Abyss hardened production Docker Compose stack.
#>
param(
    [string]$ComposeFile = "infrastructure/docker-compose.prod.yml",
    [string]$BaseUrl = "http://localhost"
)

$ErrorActionPreference = "Stop"

# 1. Fail early with actionable message if Docker Desktop daemon is stopped
$dockerOut = & docker info 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Host "[BLOCKED] Docker daemon is not running on this host." -ForegroundColor Yellow
    Write-Host "Start Docker Desktop (or dockerd) and re-run: .\scripts\staging_smoke_test.ps1" -ForegroundColor Yellow
    exit 4
}

# 2. Validate compose configuration and ensure db_tier ports are not published
$envArgs = @()
if (-not (Test-Path ".env") -and (Test-Path ".env.production.example")) {
    $envArgs = @("--env-file", ".env.production.example")
}
& docker compose @envArgs -f $ComposeFile config --quiet
if ($LASTEXITCODE -ne 0) {
    Write-Error "Compose validation failed for $ComposeFile"
    exit 1
}

$composeYaml = Get-Content -Raw $ComposeFile
foreach ($dbPort in @("5432:5432", "7474:7474", "7687:7687", "6379:6379", "9000:9000")) {
    if ($composeYaml -match [regex]::Escape($dbPort)) {
        Write-Error "Security check failed: database port mapping $dbPort found in $ComposeFile"
        exit 5
    }
}
Write-Host "[OK] Compose validated; db_tier has no host-published ports."

# 3. Build and boot hardened production stack
& docker compose -f $ComposeFile up -d --build
if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to start $ComposeFile"
    exit 1
}

# 4. Probe service health and readiness endpoints through Nginx ingress
$endpoints = @(
    "/health/cases",
    "/health/voice",
    "/health/shadow",
    "/health/chain",
    "/api/cases/ready"
)

foreach ($ep in $endpoints) {
    $url = "$BaseUrl$ep"
    $resp = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 10
    if ($resp.StatusCode -ne 200) {
        Write-Error "Probe failed for $url (HTTP $($resp.StatusCode))"
        exit 1
    }
    Write-Host "[OK] $url -> 200"
}

# 5. Confirm Alembic migration head inside case-engine container
& docker compose -f $ComposeFile exec -T case-engine alembic -c alembic.ini current
if ($LASTEXITCODE -ne 0) {
    Write-Error "Alembic migration verification failed"
    exit 1
}

Write-Host "[PASS] Eye of Abyss staging smoke check succeeded."
exit 0

