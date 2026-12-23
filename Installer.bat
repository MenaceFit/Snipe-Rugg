@echo off
rem Double-clic : installe Snipe-Rugg dans ce dossier. Tout est fait par windows\installer.ps1.
title Installation de Snipe-Rugg
cd /d "%~dp0"
if not exist "windows\installer.ps1" goto :notextracted
rem Lance depuis PowerShell 7, Windows PowerShell heriterait de modules qui ne sont pas les siens.
set "PSModulePath="
powershell -NoProfile -ExecutionPolicy Bypass -File "windows\installer.ps1" %*
set "RESULT=%ERRORLEVEL%"
if not defined SNIPE_RUGG_NO_PAUSE pause
exit /b %RESULT%

:notextracted
echo.
echo  Le zip n'a pas ete extrait.
echo  Ferme cette fenetre, fais un clic droit sur le zip, choisis "Extraire tout",
echo  puis ouvre Installer.bat dans le dossier obtenu.
echo.
if not defined SNIPE_RUGG_NO_PAUSE pause
exit /b 1
