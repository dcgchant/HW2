param(
    [Parameter(Mandatory)][string]$Image,
    [Parameter(Mandatory)][string]$Version,
    [string]$Name = 'greendex',
    [int]$Port = 8000,
    [switch]$SkipPull
)

$ErrorActionPreference = 'Stop'
$env:PYTHONUTF8 = '1'
$directory = (New-Item -ItemType Directory -Path $env:MONITOR_DIR -Force).FullName
if (Test-Path -LiteralPath (Join-Path $directory 'probe.json')) {
    throw 'Use a fresh MONITOR_DIR for each deployment.'
}
$env:MONITOR_DIR = $directory
$markers = @{ version = $Version; outcome = 'preflight failed' }
$process = $null
$failure = $null

function Save-Markers {
    [IO.File]::WriteAllText((Join-Path $directory 'deployment.json'), ($markers | ConvertTo-Json -Compress))
}

try {
    $python = (Get-Command python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    $process = Start-Process -FilePath $python -ArgumentList '-u', '.github/monitor.py' `
        -PassThru -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $directory 'monitor.stdout.log') `
        -RedirectStandardError (Join-Path $directory 'monitor.stderr.log')
    $deadline = [DateTime]::UtcNow.AddSeconds(20)
    while (-not (Test-Path -LiteralPath (Join-Path $directory 'ready'))) {
        if ($process.HasExited -or [DateTime]::UtcNow -ge $deadline) {
            throw 'The monitoring process did not record a successful analysis before deployment.'
        }
        Start-Sleep -Milliseconds 250
    }
    $markers.start = [DateTimeOffset]::UtcNow.ToString('o')
    $markers.outcome = 'running'
    Save-Markers
    & "$PSScriptRoot/deploy.ps1" -Image $Image -Version $Version -Name $Name -Port $Port -SkipPull:$SkipPull
    $markers.outcome = 'success'
} catch {
    $failure = $_
    if ($markers.start) { $markers.outcome = 'failed' }
} finally {
    if ($markers.start) { $markers.end = [DateTimeOffset]::UtcNow.ToString('o') }
    Save-Markers
    if ($process) {
        if ($markers.start -and -not $process.HasExited) { Start-Sleep -Seconds 32 }
        New-Item -ItemType File -Path (Join-Path $directory 'stop') -Force | Out-Null
        if (-not $process.WaitForExit(10000)) { Stop-Process -Id $process.Id }
        if (-not (Test-Path -LiteralPath (Join-Path $directory 'finished')) -and -not $failure) {
            throw 'The monitoring process exited without completing its request log.'
        }
    }
}
if ($failure) { throw $failure }
