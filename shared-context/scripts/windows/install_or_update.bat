@echo off
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install_or_update.ps1" %*
set EXIT_CODE=%ERRORLEVEL%
echo.
if "%EXIT_CODE%"=="0" (echo Done.) else (echo Failed with exit code %EXIT_CODE%.)
pause
exit /b %EXIT_CODE%
