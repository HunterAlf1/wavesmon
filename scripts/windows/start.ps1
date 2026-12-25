# Starts the monitor in the background (no window). Safe to run twice: if it's already
# running, this just opens the dashboard. Output goes to data\wavesmon.log.
param([switch]$NoBrowser)

$root = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$url = "http://127.0.0.1:8080"

function Test-Running {
    try { Invoke-WebRequest "$url/api/status" -UseBasicParsing -TimeoutSec 3 | Out-Null; return $true }
    catch { return $false }
}

if (-not (Test-Running)) {
    $py = (Get-Command pythonw -ErrorAction SilentlyContinue).Source
    if (-not $py) { $py = (Get-Command python -ErrorAction Stop).Source }
    $data = Join-Path $root "data"
    New-Item -ItemType Directory -Force $data | Out-Null
    $log = Join-Path $data "wavesmon.log"
    # keep the log from growing forever: one previous copy is kept
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 5MB) { Move-Item $log "$log.1" -Force }
    Start-Process -FilePath $py -ArgumentList "-m", "wavesmon" -WorkingDirectory $root `
        -WindowStyle Hidden -RedirectStandardError $log -RedirectStandardOutput "$log.out"
    for ($i = 0; $i -lt 30 -and -not (Test-Running); $i++) { Start-Sleep -Seconds 1 }
}

if (-not $NoBrowser) { Start-Process $url }
