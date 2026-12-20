# PC Command Center - one-click installer for Windows 10/11.
# Puts PC Health, PC Shield and Game Boost into ONE app with one icon and one window.
# If you installed any of the three separately before, they are replaced and your history and settings are moved over.
$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Step($t) { Write-Host ""; Write-Host "==> $t" -ForegroundColor Cyan }
function Fail($t) { Write-Host ""; Write-Host "PROBLEM: $t" -ForegroundColor Red; Read-Host "Press Enter to close"; exit 1 }

$src  = Split-Path -Parent $MyInvocation.MyCommand.Path
$dest = Join-Path $env:LOCALAPPDATA "PCCommandCenter"
$old  = @{ health = (Join-Path $env:LOCALAPPDATA "PCHealth"); shield = (Join-Path $env:LOCALAPPDATA "PCShield"); boost = (Join-Path $env:LOCALAPPDATA "GameBoost") }

foreach ($f in "hub.py", "hub.html", "app.pyw", "widget.html", "updater.py", "drivers.py", "alerts.py", "specs.py", "VERSION", "launch.ps1", "requirements.txt", "health\pchealth.py", "shield\pcshield.py", "boost\gameboost.py") {
    if (-not (Test-Path (Join-Path $src $f))) { Fail "$f is missing. Extract the whole zip first, then run install.bat from the extracted folder." }
}

# ---------------------------------------------------------------- 1. stop the old separate apps
Step "Closing the old separate apps (if any)"
foreach ($t in "PC Command Center", "PC Command Center - Sensors", "PC Health - Monitor", "PC Health - Sensors", "PC Shield", "Game Boost") {
    Stop-ScheduledTask -TaskName $t -ErrorAction SilentlyContinue
}
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match "pchealth\.py|pcshield\.py|gameboost\.py|hub\.py|app\.pyw" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-Process LibreHardwareMonitor -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 2

# ---------------------------------------------------------------- 2. files (+ move your old data over)
Step "Copying PC Command Center to $dest"
New-Item -ItemType Directory -Force -Path $dest | Out-Null
foreach ($sub in "health", "shield", "boost") { New-Item -ItemType Directory -Force -Path (Join-Path $dest $sub) | Out-Null }

# settings you already have win over the defaults in the zip
$keepHealthCfg = Join-Path $env:TEMP "pccc-health-config.json"
Remove-Item $keepHealthCfg -ErrorAction SilentlyContinue
foreach ($c in (Join-Path $dest "health\config.json"), (Join-Path $old.health "config.json")) { if (-not (Test-Path $keepHealthCfg) -and (Test-Path $c)) { Copy-Item $c $keepHealthCfg } }
$oldBoostCfg = $null
foreach ($c in (Join-Path $dest "boost\config.json"), (Join-Path $old.boost "config.json")) {
    if (-not $oldBoostCfg -and (Test-Path $c)) { try { $oldBoostCfg = Get-Content $c -Raw | ConvertFrom-Json } catch {} }
}

Get-ChildItem $src -File | Where-Object { $_.Extension -ne ".bat" } | ForEach-Object { Copy-Item $_.FullName -Destination $dest -Force }
foreach ($sub in "health", "shield", "boost") {
    Get-ChildItem (Join-Path $src $sub) -File | ForEach-Object { Copy-Item $_.FullName -Destination (Join-Path $dest $sub) -Force }
}
if (Test-Path $keepHealthCfg) { Copy-Item $keepHealthCfg (Join-Path $dest "health\config.json") -Force }
if ($oldBoostCfg) {
    try {
        $newCfg = Get-Content (Join-Path $dest "boost\config.json") -Raw | ConvertFrom-Json
        foreach ($g in $oldBoostCfg.games.PSObject.Properties) {
            if (-not $newCfg.games.PSObject.Properties[$g.Name]) { $newCfg.games | Add-Member -NotePropertyName $g.Name -NotePropertyValue $g.Value }
        }
        foreach ($k in "auto_boost", "auto_standby_clean") { if ($null -ne $oldBoostCfg.$k) { $newCfg.$k = $oldBoostCfg.$k } }
        [IO.File]::WriteAllText((Join-Path $dest "boost\config.json"), ($newCfg | ConvertTo-Json -Depth 6), (New-Object Text.UTF8Encoding $false))
    } catch {}
}
# history from the separate apps (temperature history, gaming sessions, scans and cleanups)
foreach ($pat in "pchealth.db*", "reports") {
    Get-ChildItem $old.health -Filter $pat -ErrorAction SilentlyContinue | ForEach-Object {
        if (-not (Test-Path (Join-Path $dest "health\$($_.Name)"))) { Copy-Item $_.FullName -Destination (Join-Path $dest "health") -Recurse -Force }
    }
}
$h = Join-Path $old.shield "history.json"
if ((Test-Path $h) -and -not (Test-Path (Join-Path $dest "shield\history.json"))) { Copy-Item $h (Join-Path $dest "shield") }
$lhmOld = Join-Path $old.health "LibreHardwareMonitor"
$lhmDir = Join-Path $dest "LibreHardwareMonitor"
if ((Test-Path $lhmOld) -and -not (Test-Path $lhmDir)) { Copy-Item $lhmOld $lhmDir -Recurse -Force }

# ---------------------------------------------------------------- 3. python
Step "Checking for Python"
function Find-Python {
    $cands = @()
    $cands += Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object FullName
    $cands += Get-ChildItem "$env:ProgramFiles\Python3*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object FullName
    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) { try { $p = & py.exe -3 -c "import sys;print(sys.executable)" 2>$null; if ($p) { $cands += $p.Trim() } } catch {} }
    foreach ($c in $cands) {
        if ($c -and (Test-Path $c) -and ($c -notmatch "WindowsApps")) {
            try { $v = & $c -c "import sys;print(sys.version_info[1])" 2>$null; if ([int]$v -ge 8) { return $c } } catch {}
        }
    }
    return $null
}
$python = Find-Python
if (-not $python) {
    Step "Installing Python 3.12 (one-time, takes a minute or two)"
    if (Get-Command winget.exe -ErrorAction SilentlyContinue) {
        & winget.exe install -e --id Python.Python.3.12 --scope machine --silent --accept-package-agreements --accept-source-agreements | Out-Host
    }
    $python = Find-Python
    if (-not $python) {
        $exe = Join-Path $env:TEMP "python-setup.exe"
        Invoke-WebRequest "https://www.python.org/ftp/python/3.12.8/python-3.12.8-amd64.exe" -OutFile $exe
        Start-Process $exe -ArgumentList "/quiet InstallAllUsers=1 PrependPath=1 Include_test=0" -Wait
        $python = Find-Python
    }
    if (-not $python) { Fail "Python could not be installed automatically. Install it from python.org (tick 'Add to PATH'), then run install.bat again." }
}
$pythonw = Join-Path (Split-Path $python) "pythonw.exe"
Write-Host "Using $python"
& $python -m pip install --disable-pip-version-check -q -r (Join-Path $dest "requirements.txt") | Out-Host
if ($LASTEXITCODE -ne 0) { Fail "pip could not install psutil. Check your internet connection and try again." }
Step "Installing the app window (uses the Edge WebView2 engine built into Windows 11, not Chrome)"
& $python -m pip install --disable-pip-version-check -q --upgrade pywebview | Out-Host
$webviewOk = ($LASTEXITCODE -eq 0)
if ($webviewOk) { & $python -c "import webview" 2>$null; $webviewOk = ($LASTEXITCODE -eq 0) }
if (-not $webviewOk) {
    Write-Host "The app-window package couldn't be installed, so the app will open in Chrome/Edge app mode instead." -ForegroundColor Yellow
}
# WebView2 is part of Windows 11; install it if it's somehow missing
$wv2 = Get-ItemProperty "HKLM:\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" -ErrorAction SilentlyContinue
if (-not $wv2) { $wv2 = Get-ItemProperty "HKCU:\SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}" -ErrorAction SilentlyContinue }
if (-not $wv2 -and (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
    & winget.exe install -e --id Microsoft.EdgeWebView2Runtime --silent --accept-package-agreements --accept-source-agreements | Out-Host
}

# ---------------------------------------------------------------- 4. LibreHardwareMonitor (temperatures)
$lhmExe = Get-ChildItem $lhmDir -Recurse -Filter "LibreHardwareMonitor.exe" -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $lhmExe) {
    Step "Downloading LibreHardwareMonitor (reads your temperatures)"
    try {
        $rel = Invoke-RestMethod "https://api.github.com/repos/LibreHardwareMonitor/LibreHardwareMonitor/releases/latest" -Headers @{ "User-Agent" = "PCCommandCenter-installer" }
        $zips = $rel.assets | Where-Object { $_.name -like "*.zip" -and $_.name -notmatch "^LibreHardwareMonitorLib" }
        $asset = ($zips | Where-Object { $_.name -match "net472" } | Select-Object -First 1)
        if (-not $asset) { $asset = $zips | Select-Object -First 1 }
        $zip = Join-Path $env:TEMP $asset.name
        Invoke-WebRequest $asset.browser_download_url -OutFile $zip
        New-Item -ItemType Directory -Force -Path $lhmDir | Out-Null
        Expand-Archive $zip -DestinationPath $lhmDir -Force
        Get-ChildItem $lhmDir -Recurse | Unblock-File
        $lhmExe = Get-ChildItem $lhmDir -Recurse -Filter "LibreHardwareMonitor.exe" | Select-Object -First 1
    } catch { Write-Host "Could not download LibreHardwareMonitor ($_). Everything else still works; temperatures will show as not connected." -ForegroundColor Yellow }
}
if ($lhmExe) {
@"
<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <appSettings>
    <add key="runWebServerMenuItem" value="true" />
    <add key="listenerPort" value="8085" />
    <add key="startMinMenuItem" value="true" />
    <add key="minTrayMenuItem" value="true" />
    <add key="minCloseMenuItem" value="true" />
  </appSettings>
</configuration>
"@ | Set-Content -Path (Join-Path $lhmExe.DirectoryName "LibreHardwareMonitor.config") -Encoding UTF8
}

# ---------------------------------------------------------------- 5. one background task (admin, no prompts) + sensors
Step "Setting PC Command Center to start when you sign in"
foreach ($t in "PC Health - Monitor", "PC Health - Sensors", "PC Shield", "Game Boost") {
    Unregister-ScheduledTask -TaskName $t -Confirm:$false -ErrorAction SilentlyContinue
}
$user = "$env:USERDOMAIN\$env:USERNAME"
$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -MultipleInstances IgnoreNew -Priority 4
$trg = New-ScheduledTaskTrigger -AtLogOn -User $user
$pri = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Highest
if ($lhmExe) {
    $a1 = New-ScheduledTaskAction -Execute $lhmExe.FullName -WorkingDirectory $lhmExe.DirectoryName
    Register-ScheduledTask -TaskName "PC Command Center - Sensors" -Action $a1 -Trigger $trg -Principal $pri -Settings $set -Force | Out-Null
}
$a2 = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$dest\hub.py`"" -WorkingDirectory $dest
Register-ScheduledTask -TaskName "PC Command Center" -Action $a2 -Trigger $trg -Principal $pri -Settings $set -Force | Out-Null

# ---------------------------------------------------------------- 6. app icon + widget icon (old icons removed)
Step "Adding the PC Command Center icon to your Desktop and Start menu"
$places = @([Environment]::GetFolderPath("Desktop"), (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"))
foreach ($p in $places) { foreach ($n in "PC Health", "PC Shield", "Game Boost") { Remove-Item (Join-Path $p "$n.lnk") -ErrorAction SilentlyContinue } }
$ws = New-Object -ComObject WScript.Shell
foreach ($p in $places) {
    $lnk = $ws.CreateShortcut((Join-Path $p "PC Command Center.lnk"))
    $lnk.TargetPath = $pythonw
    $lnk.Arguments = "`"$dest\app.pyw`""
    $lnk.WorkingDirectory = $dest
    $lnk.IconLocation = "$dest\hub.ico,0"
    $lnk.Description = "PC Health, PC Shield and Game Boost in one app"
    $lnk.Save()
    $lnk = $ws.CreateShortcut((Join-Path $p "PC Widget.lnk"))
    $lnk.TargetPath = $pythonw
    $lnk.Arguments = "`"$dest\app.pyw`" --widget"
    $lnk.WorkingDirectory = $dest
    $lnk.IconLocation = "$dest\hub.ico,0"
    $lnk.Description = "PC Command Center desktop widget"
    $lnk.Save()
}

# ---------------------------------------------------------------- 7. old folders (everything useful was copied above)
foreach ($d in $old.Values) { if (Test-Path $d) { Remove-Item $d -Recurse -Force -ErrorAction SilentlyContinue } }

# ---------------------------------------------------------------- 8. go
Step "Starting PC Command Center"
if ($lhmExe) { Start-ScheduledTask -TaskName "PC Command Center - Sensors"; Start-Sleep -Seconds 3 }
Start-ScheduledTask -TaskName "PC Command Center"
Start-Sleep -Seconds 3
# open through Explorer so the window runs as you (not as administrator), like double-clicking the icon
Start-Process explorer.exe -ArgumentList "`"$(Join-Path ([Environment]::GetFolderPath('Desktop')) 'PC Command Center.lnk')`""
Write-Host ""
Write-Host "All done! PC Command Center is opening in its own app window." -ForegroundColor Green
Write-Host "Desktop icons: 'PC Command Center' (the app) and 'PC Widget' (the small desktop widget)." -ForegroundColor Green
Write-Host "PC Health, PC Shield and Game Boost are all inside it (left-hand menu). The old separate icons were removed." -ForegroundColor Green
Write-Host "Game Boost still boosts automatically when you launch a game, and Ctrl + Alt + B still works in-game." -ForegroundColor Green
Write-Host ""
Read-Host "Press Enter to close this window"
