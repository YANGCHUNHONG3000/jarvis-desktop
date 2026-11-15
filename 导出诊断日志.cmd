@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0installers\Export-JarvisLogs.ps1" %*
pause
