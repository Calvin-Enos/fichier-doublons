@echo off
setlocal EnableExtensions
chcp 65001 >nul

rem  Lance FICHIERS DOUBLONS. Double-clic (menu interactif), ou :
rem    run.bat "D:\Documents"     run.bat "D:\Documents" --deplacer     run.bat --comparer "D:\A" "E:\B"     run.bat --help
rem  Au premier lancement, setup.bat est exécuté automatiquement.

set "ICI=%CD%"
cd /d "%~dp0"
set "SANS_ARGS=1"
if not "%~1"=="" set "SANS_ARGS="
set "PY=%~dp0.venv\Scripts\python.exe"
set "PYARGS="

if not exist "%PY%" goto :installer
"%PY%" %PYARGS% -c "import sys" >nul 2>&1 || goto :installer
goto :lancer

:installer
echo   Premier lancement : installation de l'environnement Python...
call "%~dp0setup.bat" --no-pause
if errorlevel 1 goto :setup_echec
if not exist "%PY%" goto :setup_echec

:lancer
rem  retour au dossier de départ : les chemins relatifs passés en argument restent valables
cd /d "%ICI%"
"%PY%" %PYARGS% "%~dp0fichier_doublons.py" %*
set "RC=%ERRORLEVEL%"
if defined SANS_ARGS (
    echo.
    pause
)
if not "%RC%"=="0" if not "%RC%"=="130" if not defined SANS_ARGS (
    echo.
    echo   [INFO] Le script s'est terminé avec le code %RC%.
)
exit /b %RC%

:setup_echec
echo.
echo   [ERREUR] L'installation n'a pas abouti : lis les messages ci-dessus, corrige, puis relance run.bat.
pause
exit /b 1
