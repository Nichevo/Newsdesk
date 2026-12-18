@echo off
rem Start Newsdesk: the worker (collects and processes) and the local API with the
rem Desk page, each in its own window, then open the Desk. Close the windows to stop.
cd /d "%~dp0"
call "%~dp0scripts\find-conda.bat" || exit /b 1
call "%CONDA_BAT%" activate newsdesk || (echo Run setup.bat first. & exit /b 1)
start "Newsdesk worker" cmd /k newsdesk-worker
start "Newsdesk API" cmd /k newsdesk-api
set "CURL=%SystemRoot%\System32\curl.exe"
echo Waiting for the Desk to start...
for /l %%n in (1,1,30) do (
  "%CURL%" -s -o nul http://127.0.0.1:8020/health 2>nul && goto ready
  "%SystemRoot%\System32\timeout.exe" /t 1 /nobreak >nul
)
echo The Desk has not answered yet. Look in the "Newsdesk API" window for an error.
exit /b 1
:ready
start "" http://localhost:8020
exit /b 0
