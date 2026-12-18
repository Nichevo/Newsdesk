@echo off
rem Start Newsdesk by itself each time you sign in to Windows (minimised, no browser).
rem Run once. To stop it starting by itself: autostart.bat --off
if /i "%~1"=="--off" (
  schtasks /delete /tn "Newsdesk" /f && echo Newsdesk will no longer start by itself.
  goto :end
)
schtasks /create /tn "Newsdesk" /sc onlogon /tr "\"%~dp0start.bat\" --quiet" /rl limited /f || goto :end
echo Newsdesk will now start by itself when you sign in. Turn off with: autostart.bat --off
:end
if not defined ND_NO_PAUSE pause
