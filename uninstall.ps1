# Removes PC Command Center. Anything Game Boost changed is put back first (power plan, app priorities,
# "Always start at High priority" switches). Your Windows security settings are left as they are.
$dest = Join-Path $env:LOCALAPPDATA "PCCommandCenter"
foreach ($t in "PC Command Center", "PC Command Center - Sensors") { Unregister-ScheduledTask -TaskName $t -Confirm:$false -ErrorAction SilentlyContinue }
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match "pchealth\.py|pcshield\.py|gameboost\.py|hub\.py|app\.pyw" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Get-Process LibreHardwareMonitor -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Seconds 1

$state = Join-Path $dest "boost\boost_state.json"
if (Test-Path $state) {
    try {
        $st = Get-Content $state -Raw | ConvertFrom-Json
        if ($st.plan_before) { powercfg /setactive $st.plan_before | Out-Null }
        foreach ($l in $st.lowered.PSObject.Properties) {
            $pp = Get-Process -Id ([int]$l.Name) -ErrorAction SilentlyContinue
            if ($pp -and $pp.PriorityClass -eq "BelowNormal") { $pp.PriorityClass = "Normal" }
        }
    } catch {}
}
$ifeo = "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options"
$cfg = Join-Path $dest "boost\config.json"
if (Test-Path $cfg) {
    try {
        foreach ($g in (Get-Content $cfg -Raw | ConvertFrom-Json).games.PSObject.Properties.Name) {
            $k = Join-Path $ifeo "$g\PerfOptions"
            if ((Get-ItemProperty $k -Name CpuPriorityClass -ErrorAction SilentlyContinue).CpuPriorityClass -eq 3) { Remove-Item $k -Recurse -Force -ErrorAction SilentlyContinue }
        }
    } catch {}
}
foreach ($p in [Environment]::GetFolderPath("Desktop"), (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs")) {
    Remove-Item (Join-Path $p "PC Command Center.lnk") -ErrorAction SilentlyContinue
    Remove-Item (Join-Path $p "PC Widget.lnk") -ErrorAction SilentlyContinue
}
Remove-Item (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup\PC Command Center Widget.lnk") -ErrorAction SilentlyContinue
Remove-Item $dest -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "PC Command Center has been removed and Game Boost's changes were put back." -ForegroundColor Green
Read-Host "Press Enter to close"
