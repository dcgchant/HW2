param(
    [Parameter(Mandatory)][string]$Image,
    [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9_.-]{1,64}$')][string]$Version,
    [ValidatePattern('^[a-z][a-z0-9-]+$')][string]$Name = 'greendex',
    [ValidateRange(1024, 65535)][int]$Port = 8000,
    [switch]$SkipPull
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false

function Invoke-Docker {
    $result = & docker @args
    if ($LASTEXITCODE -ne 0) { throw "Docker $($args[0]) failed (exit $LASTEXITCODE)." }
    $result
}

function Wait-Backend([string]$Url) {
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    do {
        try {
            $health = Invoke-WebRequest "$Url/api/health" -UseBasicParsing -TimeoutSec 2
            $payload = $health.Content | ConvertFrom-Json
            if ($payload.ready -and $payload.provider -eq 'CPUExecutionProvider' -and
                $health.Headers['X-Deployment-Version'] -contains $Version) { return }
        } catch {
            # Retry while the backend loads or old proxy workers are draining.
        }
        Start-Sleep -Milliseconds 500
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Version $Version did not become ready on $Url."
}

$proxy = "$Name-proxy"
$network = "$Name-net"
$suffix = [guid]::NewGuid().ToString('N').Substring(0, 10)
$backend = "$Name-api-$suffix"
$proxyImage = 'nginx:1.28-alpine'
$owner = 'io.greendex.managed'
$containers = @(Invoke-Docker container ls -a --format '{{.Names}}')
$existingProxy = $containers -contains $proxy
$legacy = $containers -contains $Name
$oldBackend = $null
$candidateId = $null
$newProxyId = $null
$legacyStopped = $false
$configChanged = $false
$configPath = '/etc/nginx/conf.d/default.conf'
$baseUrl = "http://127.0.0.1:$Port"
$tempConfig = Join-Path ([IO.Path]::GetTempPath()) "$backend.conf"

foreach ($existingName in @($proxy, $Name)) {
    if ($containers -contains $existingName) {
        $info = (Invoke-Docker container inspect $existingName | ConvertFrom-Json)[0]
        $expectedOwner = if ($existingName -eq $proxy) { 'proxy' } else { 'local-deploy' }
        if ($info.Config.Labels.$owner -ne $expectedOwner) {
            throw "Container '$existingName' is outside this deployment."
        }
    }
}
if ($existingProxy -and $legacy) { throw 'Both the legacy service and proxy exist. Check port ownership.' }
if ($existingProxy) {
    $activeConfig = (Invoke-Docker exec $proxy cat $configPath) -join "`n"
    if ($activeConfig -notmatch ('proxy_pass http://(' + [regex]::Escape($Name) + '-api-[a-f0-9]{10}):8000;')) {
        throw 'The active proxy configuration does not identify a managed backend.'
    }
    $oldBackend = $Matches[1]
}
if (-not $SkipPull) {
    Invoke-Docker pull --platform linux/amd64 $Image | Out-Host
}
if (-not $existingProxy) {
    Invoke-Docker pull --platform linux/amd64 $proxyImage | Out-Host
}
$imageId = Invoke-Docker image inspect --format '{{.Id}}' $Image
if ((Invoke-Docker network ls --format '{{.Name}}') -notcontains $network) {
    Invoke-Docker network create --label "$owner=network" $network | Out-Host
}
$networkInfo = (Invoke-Docker network inspect $network | ConvertFrom-Json)[0]
if ($networkInfo.Labels.$owner -ne 'network') { throw "Network '$network' is outside this deployment." }

try {
    $candidateId = Invoke-Docker create --name $backend --network $network --restart unless-stopped `
        --label "$owner=backend" --env "DEPLOYMENT_VERSION=$Version" --publish '127.0.0.1::8000' $imageId
    Invoke-Docker start $candidateId | Out-Host
    $candidateAddress = Invoke-Docker port $candidateId 8000/tcp
    Wait-Backend "http://$candidateAddress"

    $config = @"
server {
    listen 8000;
    client_max_body_size 11m;
    location / {
        proxy_pass http://${backend}:8000;
        proxy_http_version 1.1;
        proxy_read_timeout 125s;
    }
}
"@
    [IO.File]::WriteAllText($tempConfig, $config)

    if ($existingProxy) {
        Invoke-Docker exec $proxy cp $configPath "$configPath.rollback"
        Invoke-Docker cp $tempConfig "${proxy}:$configPath.new"
        Invoke-Docker exec $proxy mv "$configPath.new" $configPath
        $configChanged = $true
        Invoke-Docker exec $proxy nginx -t | Out-Host
        Invoke-Docker exec $proxy nginx -s reload | Out-Host
    } else {
        $newProxyId = Invoke-Docker create --name $proxy --network $network --restart unless-stopped `
            --label "$owner=proxy" --publish "127.0.0.1:${Port}:8000" $proxyImage
        Invoke-Docker cp $tempConfig "${proxy}:$configPath"
        if ($legacy) {
            Write-Host 'One-time migration from direct port binding to a stable proxy.'
            Invoke-Docker stop --timeout 10 $Name | Out-Host
            $legacyStopped = $true
        }
        Invoke-Docker start $newProxyId | Out-Host
    }
    Wait-Backend $baseUrl
    $page = Invoke-WebRequest $baseUrl -UseBasicParsing -TimeoutSec 3
    if (-not $page.Content.Contains('file-input')) { throw 'The application page was not served.' }
} catch {
    $failure = $_
    if ($candidateId) { & docker logs --tail 60 $candidateId 2>&1 | Out-Host }
    if ($newProxyId) {
        & docker logs --tail 60 $newProxyId 2>&1 | Out-Host
        Invoke-Docker rm --force $newProxyId | Out-Host
    }
    if ($configChanged) {
        Invoke-Docker exec $proxy mv "$configPath.rollback" $configPath
        Invoke-Docker exec $proxy nginx -s reload | Out-Host
    }
    if ($legacyStopped) { Invoke-Docker start $Name | Out-Host }
    if ($candidateId) { Invoke-Docker rm --force $candidateId | Out-Host }
    throw $failure
} finally {
    Remove-Item -LiteralPath $tempConfig -ErrorAction SilentlyContinue
}

# Keep the immediately previous backend running so old workers can drain.
$older = Invoke-Docker container ls -a --filter "network=$network" --filter "label=$owner=backend" --format '{{.Names}}'
foreach ($stale in $older) {
    if ($stale -notin @($backend, $oldBackend)) { Invoke-Docker rm --force $stale | Out-Host }
}
if ($legacyStopped) { Invoke-Docker rm $Name | Out-Host }
Write-Host "GreenDex $Version is ready at $baseUrl"
