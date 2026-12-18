@echo off
rem Start Newsdesk: the worker (collects and processes) and the local API with the
rem Desk page, each in its own window, then open the Desk. Close the windows to stop.
rem start.bat --quiet starts both minimised and does not open the browser (used at sign-in).
cd /d "%~dp0"
call "%~dp0scripts\find-conda.bat" || exit /b 1
call "%CONDA_BAT%" activate newsdesk || (echo Run setup.bat first. & exit /b 1)
set "CURL=%SystemRoot%\System32\curl.exe"
"%CURL%" -s -o nul http://127.0.0.1:8020/health 2>nul && (echo Newsdesk is already running. & exit /b 0)
set "ND_MIN="
if /i "%~1"=="--quiet" set "ND_MIN=/min"
start "Newsdesk worker" %ND_MIN% cmd /k newsdesk-worker
start "Newsdesk API" %ND_MIN% cmd /k newsdesk-api
echo Waiting for the Desk to start...
for /l %%n in (1,1,30) do (
  "%CURL%" -s -o nul http://127.0.0.1:8020/health 2>nul && goto ready
  "%SystemRoot%\System32\timeout.exe" /t 1 /nobreak >nul
)
echo The Desk has not answered yet. Look in the "Newsdesk API" window for an error.
exit /b 1
:ready
if /i "%~1"=="--quiet" exit /b 0
start "" http://localhost:8020
exit /b 0
