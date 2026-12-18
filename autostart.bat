@echo off
rem Start Newsdesk by itself each time you sign in to Windows (minimised, no browser).
rem Puts a shortcut in your Startup folder; no administrator rights needed.
rem Run once. To stop it starting by itself: autostart.bat --off
set "ND_LNK=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Newsdesk.lnk"
if /i "%~1"=="--off" (
  del "%ND_LNK%" 2>nul
  echo Newsdesk will no longer start by itself.
  goto :end
)
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:ND_LNK); $s.TargetPath='%~dp0start.bat'; $s.Arguments='--quiet'; $s.WorkingDirectory='%~dp0'; $s.WindowStyle=7; $s.Save()" || goto :end
echo Newsdesk will now start by itself when you sign in. Turn off with: autostart.bat --off
:end
if not defined ND_NO_PAUSE pause
