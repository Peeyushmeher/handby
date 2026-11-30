@echo off
rem Handby for Windows: double-click this file. It runs install.ps1 from this folder, for this user only.
set "D=%~dp0"
rem in a git clone this file sits in scripts\, next to the repo root
if not exist "%D%install.ps1" set "D=%~dp0..\"
cd /d "%D%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%D%install.ps1" -Yes --non-interactive %*
if errorlevel 1 (echo. & echo The install stopped. The reason is in the lines above.)
pause
