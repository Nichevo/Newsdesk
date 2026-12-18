@echo off
rem Check every news source once and list which work. Add source ids (or the start of them)
rem to check only some, e.g. check.bat bbc tg_ . Results also go to var\out\source-check.csv.
cd /d "%~dp0"
call "%~dp0scripts\find-conda.bat" || goto :end
call "%CONDA_BAT%" activate newsdesk || (echo Run setup.bat first. & goto :end)
newsdesk-check %*
:end
if not defined ND_NO_PAUSE pause
