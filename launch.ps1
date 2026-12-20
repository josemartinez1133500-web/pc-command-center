# Opens the PC Command Center window. Starts the background service first if it isn't running.
$url = "http://localhost:8790"
function Up { try { Invoke-WebRequest "$url/api/summary" -UseBasicParsing -TimeoutSec 6 | Out-Null; return $true } catch { return $false } }
if (-not (Up)) {
    Start-ScheduledTask -TaskName "PC Command Center - Sensors" -ErrorAction SilentlyContinue
    Start-ScheduledTask -TaskName "PC Command Center" -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 25 -and -not (Up); $i++) { Start-Sleep -Milliseconds 700 }
}
# Chrome or Edge "app mode": its own window with no tabs or address bar, like a normal app.
$browsers = @(
  "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
  "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
  "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe",
  "${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
  "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe")
$b = $browsers | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if ($b) { Start-Process $b -ArgumentList "--app=$url", "--window-size=1600,980" } else { Start-Process $url }
