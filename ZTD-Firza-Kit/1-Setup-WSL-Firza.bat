@echo off
setlocal
echo ============================================================
echo  ZTD - SETUP WSL FIRZA (one-time, needs Administrator)
echo ============================================================
echo.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp01-setup-wsl-firza.ps1"
echo.
echo SETUP_EXIT_CODE=%ERRORLEVEL%
pause
