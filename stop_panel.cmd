@echo off
setlocal
set "BASE_DIR=%~dp0"
if "%BASE_DIR:~-1%"=="\" set "BASE_DIR=%BASE_DIR:~0,-1%"
rem Stop ONLY python/pythonw processes that run the Home Admin panel (no blind taskkill by PID).
powershell -NoProfile -Command "$base = '%BASE_DIR%'; Get-CimInstance Win32_Process | Where-Object { $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -and ($_.CommandLine -like '*start_panel.pyw*' -or $_.CommandLine -like ('*' + $base + '\app.py*')) } | ForEach-Object { Write-Output ('Stopping panel PID ' + $_.ProcessId); Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
if exist "%BASE_DIR%\panel.pid" del /F /Q "%BASE_DIR%\panel.pid" >nul 2>&1
echo Done.
