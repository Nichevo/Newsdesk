@echo off
rem First-time setup on Windows. Run from this folder (PowerShell: .\setup.bat).
rem Creates the "newsdesk" conda environment and keeps data in this folder's var\.
setlocal
cd /d "%~dp0"
call "%~dp0scripts\find-conda.bat" || goto :fail
call "%CONDA_BAT%" env list | findstr /b /c:"newsdesk " >nul
if errorlevel 1 (
  echo Creating the newsdesk conda environment...
  call "%CONDA_BAT%" env create -f environment.yml || goto :fail
) else (
  echo Updating the newsdesk conda environment...
  call "%CONDA_BAT%" env update -n newsdesk -f environment.yml || goto :fail
)
call "%CONDA_BAT%" env config vars set -n newsdesk NEWSDESK_HOME=%~dp0var >nul || goto :fail
set ND_NO_PAUSE=1
call "%~dp0update.bat" || goto :fail
echo.
echo Setup done. Data will be kept in %~dp0var
echo Start Newsdesk with: start.bat
echo.
if not defined ND_NO_PAUSE pause
exit /b 0

:fail
echo.
echo Setup stopped; see the message above.
echo.
if not defined ND_NO_PAUSE pause
exit /b 1
