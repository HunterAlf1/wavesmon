# Stops the monitor from starting at logon. The desktop shortcuts stay, so you can still
# start it by hand. It does not stop a monitor that is running now (use Stop WavesMon).
$link = Join-Path ([Environment]::GetFolderPath("Startup")) "WavesMon.lnk"
if (Test-Path $link) { Remove-Item $link; Write-Host "WavesMon no longer starts at logon." }
else { Write-Host "WavesMon wasn't set to start at logon." }
