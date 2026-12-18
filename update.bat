@echo off
rem Bring this copy up to date: the latest code from GitHub, then any new Python
rem packages. Data in var\ is never touched. Run with Newsdesk stopped.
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
if not defined ND_NO_PAUSE pause
exit /b 0

:fail
echo Update stopped; see the message above.
if not defined ND_NO_PAUSE pause
exit /b 1
