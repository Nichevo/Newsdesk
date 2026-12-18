@echo off
rem Bring this copy up to date: the latest code from GitHub, then any new Python
rem packages. Data in var\ is never touched. If Newsdesk is running it is
rem stopped first (Windows locks its programs) and started again at the end.
rem git pull may rewrite this file while cmd is still reading it, so run from a copy.
if not "%~1"=="--from-copy" (
  copy /y "%~f0" "%TEMP%\newsdesk-update.bat" >nul
  call "%TEMP%\newsdesk-update.bat" --from-copy "%~dp0."
  exit /b
)
setlocal
cd /d "%~f2"
call scripts\find-conda.bat || goto :fail
call "%CONDA_BAT%" activate newsdesk || (echo Run setup.bat first. & goto :fail)
set "ND_WAS_RUNNING="
"%SystemRoot%\System32\tasklist.exe" /fi "imagename eq newsdesk-worker.exe" 2>nul | "%SystemRoot%\System32\find.exe" /i "newsdesk-worker.exe" >nul && set "ND_WAS_RUNNING=1"
"%SystemRoot%\System32\tasklist.exe" /fi "imagename eq newsdesk-api.exe" 2>nul | "%SystemRoot%\System32\find.exe" /i "newsdesk-api.exe" >nul && set "ND_WAS_RUNNING=1"
if defined ND_WAS_RUNNING (
  echo Stopping Newsdesk for the update...
  "%SystemRoot%\System32\taskkill.exe" /f /im newsdesk-worker.exe >nul 2>&1
  "%SystemRoot%\System32\taskkill.exe" /f /im newsdesk-api.exe >nul 2>&1
  "%SystemRoot%\System32\timeout.exe" /t 2 /nobreak >nul
)
if not exist ".git" goto :nogit
echo Fetching the latest code...
git pull --ff-only || goto :fail
goto :packages
:nogit
echo Not linked to GitHub yet, so no code to fetch.
:packages
echo Installing Python packages...
python -m pip install -q -e ".[test]" || goto :fail
python -c "from newsdesk import db; c=db.connect(); print('Database at version', db.migrate(c))" || goto :fail
echo Up to date.
if defined ND_WAS_RUNNING (
  echo Starting Newsdesk again...
  call start.bat --quiet
)
if not defined ND_NO_PAUSE pause
exit /b 0

:fail
echo Update stopped; see the message above.
if defined ND_WAS_RUNNING echo Newsdesk was stopped for the update; run start.bat to start it again.
if not defined ND_NO_PAUSE pause
exit /b 1
