@echo off
rem Handby for Windows: double-click to remove it for this user. It asks first; nothing is removed before you choose.
setlocal
set "APP=Handby"
set "P=%LOCALAPPDATA%\%APP%"
set "PY=%P%\.venv\Scripts\python.exe"
if not exist "%PY%" (echo %APP% is not installed for this user: no %P% & pause & exit /b 1)
echo What do you want to remove?
echo   1  %APP% only: the program, its login task, pairing, keys and voice models
echo   2  %APP% and Tailscale
echo   3  %APP% and Claude Code (your settings and memory in %USERPROFILE%\.claude are kept)
echo   4  Everything above
echo   0  Cancel
set "C="
set /p "C=Type a number and press Enter: "
set "ALSO="
if "%C%"=="2" set "ALSO=--also tailscale"
if "%C%"=="3" set "ALSO=--also claude"
if "%C%"=="4" set "ALSO=--also tailscale --also claude"
if not "%C%"=="1" if not defined ALSO (echo Nothing removed. & pause & exit /b 0)
"%PY%" "%P%\bin\handby.py" uninstall --purge %ALSO%
rem the program folder holds the Python that just ran, so it goes last, from outside it
cd /d "%TEMP%"
rmdir /s /q "%P%" 2>nul
if exist "%P%" (echo Could not delete %P%: close any %APP% windows and delete it by hand.) else (echo Deleted %P%)
echo Done.
pause
