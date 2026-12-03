@echo off
rem One-click start for Windows. Double-click this file.
rem   start.bat          start the bot + dashboard
rem   start.bat setup    answer a few questions to change settings / add a key
rem   start.bat check    test settings, price feed and key without trading
rem Nothing needs to be installed except Python 3.9 or newer.

setlocal
cd /d "%~dp0"

rem Find a Python that is new enough ("py" is the Windows launcher).
set "PY="
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" >nul 2>&1 && set "PY=python"
if not defined PY (
    echo Python 3.9 or newer is needed.
    echo Get it from https://www.python.org/downloads/ and tick "Add python.exe to PATH" when installing.
    pause
    exit /b 1
)

if not "%~1"=="" (
    %PY% -m autobot %*
    pause
    exit /b
)

if not exist ".env" (
    echo First run: let's set things up. Press Enter to accept the safe defaults.
    %PY% -m autobot setup
    if errorlevel 1 (
        pause
        exit /b 1
    )
)

%PY% -m autobot run
pause
