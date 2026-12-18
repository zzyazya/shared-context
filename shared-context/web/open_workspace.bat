@echo off
setlocal
set "STATE_HOME=%SHARED_CONTEXT_HOME%"
if not defined STATE_HOME set "STATE_HOME=%USERPROFILE%\.shared-context"
if not exist "%STATE_HOME%\device.json" if exist "%USERPROFILE%\.shared-context-dev\device.json" set "STATE_HOME=%USERPROFILE%\.shared-context-dev"
set "WEB_URL=%SHARED_CONTEXT_WEB_URL%"
if not defined WEB_URL set "WEB_URL=http://10.226.101.170:18767"
set "PYTHON=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"
"%PYTHON%" "%~dp0broker.py" --home "%STATE_HOME%" --open "%WEB_URL%"
if errorlevel 1 pause
