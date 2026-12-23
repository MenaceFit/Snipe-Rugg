@echo off
rem Double-clic : ouvre Snipe-Rugg. Fermer cette fenetre noire arrete le programme.
title Snipe-Rugg
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\snipe-rugg.exe" goto :install
".venv\Scripts\python.exe" -m snipe_rugg.cli app %*
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" if not defined SNIPE_RUGG_NO_PAUSE pause
exit /b %RESULT%

:install
echo  Snipe-Rugg n'est pas encore installe : ouverture de l'installation.
call Installer.bat
exit /b %ERRORLEVEL%
