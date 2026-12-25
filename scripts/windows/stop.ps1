# Stops the monitor cleanly (same as the dashboard's "Stop monitor" button).
# If it doesn't answer, the python process running "-m wavesmon" is ended instead.
$url = "http://127.0.0.1:8080"
try {
    Invoke-WebRequest "$url/api/stop" -Method Post -Headers @{ "X-Requested-With" = "wavesmon" } `
        -UseBasicParsing -TimeoutSec 5 | Out-Null
    Write-Host "WavesMon is stopping."
} catch {
    $procs = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" |
        Where-Object { $_.CommandLine -match '-m\s+wavesmon' }
    if ($procs) { $procs | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }; Write-Host "WavesMon stopped." }
    else { Write-Host "WavesMon isn't running." }
}
Start-Sleep -Seconds 2
