# PC Command Center

PC Health, PC Shield and Game Boost in ONE app: one icon, one window, one menu on the left.

## Install (one time)
1. Extract the whole zip (right-click → Extract All).
2. Double-click **install.bat** and click **Yes** when Windows asks.
3. Open **PC Command Center** from your Desktop. It's its own app window with its own taskbar icon, not a Chrome tab.

## Desktop widget
A small panel that stays on your desktop with CPU/GPU temperatures, health and security scores, ping, RAM, a Boost button and the one thing that needs your attention.
- Open it with the **PC Widget** icon, or the **Desktop widget** switch at the bottom of the app's menu.
- Drag it by its top bar; it remembers where you put it.
- **⋯ menu:** keep on top of other windows, and show it when Windows starts.

If you installed the three apps separately before, the installer replaces them. It moves your temperature history, gaming sessions, scan and cleanup history, email report settings and Game Boost games over, then removes the old icons.

## What's inside
- **Overview:** health score, security score, boost on/off, CPU and GPU temperatures, ping, storage, and one list of everything that needs your attention. The quick buttons at the top are Boost now, Free RAM, Quick virus scan and Speed test.
- **PC Health:** temperatures, fans, RAM, motherboard, PSU, network, gaming sessions and the weekly report.
- **PC Shield:** antivirus scans, junk cleanup, bloatware, startup apps, security checklist and repair tools.
- **Game Boost:** one-click boost, automatic boost when a game starts, Ctrl + Alt + B in-game, and the input-lag checklist.

Everything runs in the background from the moment you sign in. Closing the window doesn't stop anything; Game Boost still boosts your games automatically.

## Updates
At the bottom of the app's left menu: **Check for updates**, or **Update available** when there's a new version. One click downloads it from this repository, keeps your settings, history and games, and restarts the app in about 10 seconds. The app also checks by itself every few hours.

For maintainers: bump `VERSION` and `version.json` (same number, plus notes) in the same commit. Installed apps compare against `version.json` on the `main` branch.

## Uninstall
Double-click **uninstall.bat**. It first undoes anything Game Boost changed, then removes the app.

## If something looks wrong
Logs are in `%LOCALAPPDATA%\PCCommandCenter` (`hub.log`, and `boost\gameboost.log`).
