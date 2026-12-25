# Makes the monitor start by itself (hidden) whenever you log in to Windows, and puts
# "Start WavesMon" and "Stop WavesMon" shortcuts on the desktop. No admin rights needed.
$here = $PSScriptRoot
$shell = New-Object -ComObject WScript.Shell
$ps = Join-Path $env:WINDIR "System32\WindowsPowerShell\v1.0\powershell.exe"

function New-Shortcut($path, $script, $extra, $desc, $hidden) {
    $s = $shell.CreateShortcut($path)
    $s.TargetPath = $ps
    $s.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$(Join-Path $here $script)`" $extra"
    $s.WorkingDirectory = $here
    $s.Description = $desc
    $s.IconLocation = "$env:WINDIR\System32\shell32.dll,$(if ($hidden) { 137 } else { 131 })"
    if ($hidden) { $s.WindowStyle = 7 }   # minimized
    $s.Save()
}

$startup = [Environment]::GetFolderPath("Startup")
$desktop = [Environment]::GetFolderPath("Desktop")
New-Shortcut (Join-Path $startup "WavesMon.lnk") "start.ps1" "-NoBrowser" "Starts the Waves ecosystem monitor at logon" $true
New-Shortcut (Join-Path $desktop "Start WavesMon.lnk") "start.ps1" "" "Start the Waves monitor and open its dashboard" $false
New-Shortcut (Join-Path $desktop "Stop WavesMon.lnk") "stop.ps1" "" "Stop the Waves monitor" $false
Write-Host "WavesMon will start at every logon. Desktop shortcuts: Start WavesMon, Stop WavesMon."
