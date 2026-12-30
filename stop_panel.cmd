@echo off
setlocal
rem Stop ONLY python/pythonw processes that run the Home Admin panel (no blind taskkill by PID).
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -and ($_.CommandLine -like '*start_panel.pyw*' -or $_.CommandLine -like '*home-admin\app.py*') } | ForEach-Object { Write-Output ('Stopping panel PID ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
if exist "C:\Users\aidar\home-admin\panel.pid" del /F /Q "C:\Users\aidar\home-admin\panel.pid" >nul 2>&1
echo Done.
