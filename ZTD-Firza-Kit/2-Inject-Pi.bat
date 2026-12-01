@echo off
setlocal
echo ============================================================
echo  ZTD - INJECT PI (image per-device, image generik tidak diubah)
echo ============================================================
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp02-inject-and-prepare.ps1"
echo.
echo INJECT_EXIT_CODE=%ERRORLEVEL%
pause
