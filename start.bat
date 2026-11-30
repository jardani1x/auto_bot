@echo off
rem autobot one-click launcher for Windows. Double-click it, or run from a terminal:
rem
rem   start.bat               live Base prices (paper trading)
rem   start.bat --simulate    offline demo prices
rem
rem 1. Finds Python 3.10+; if missing, offers to install Python 3.12 for your user with winget (asks first, no admin).
rem 2. Creates .venv if missing.
rem 3. Installs the libraries into .venv if any are missing or pyproject.toml changed.
rem 4. Opens the dashboard in a second window and the browser, then runs the bot in this window.
rem
rem Optional environment variables:
rem   AUTOBOT_NONINTERACTIVE=1  never ask questions or pause (answers "no" to installing Python)
rem   AUTOBOT_NO_DASHBOARD=1    only run the bot
rem   AUTOBOT_NO_BROWSER=1      do not open the browser
rem
rem Paper trading only: nothing here can sign or send a transaction.

setlocal EnableExtensions
cd /d "%~dp0"
echo === autobot launcher (paper trading only, never signs transactions) ===

rem ---- 1. Python ----
set "PY="
call :try_python py -3
if not defined PY call :try_python python
if not defined PY call :try_python python3
if not defined PY call :try_python "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY call :try_python "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if defined PY goto have_python

echo Python 3.10 or newer was not found.
where winget >nul 2>&1
if errorlevel 1 goto no_winget
if "%AUTOBOT_NONINTERACTIVE%"=="1" goto no_python
choice /C YN /M "Install Python 3.12 for your user account now with winget (no admin needed)"
if errorlevel 2 goto no_python
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
call :try_python "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PY call :try_python py -3
if defined PY goto have_python
echo Python was installed, but this window cannot see it yet.
echo Close this window and run start.bat again.
goto fail

:no_winget
echo winget is not available on this PC.
:no_python
echo Install Python 3.10+ from https://www.python.org/downloads/windows/
echo and tick "Add python.exe to PATH" in the installer, then run start.bat again.
goto fail

:have_python
echo Python: %PY%

rem ---- 2. Virtual environment ----
set "VPY=.venv\Scripts\python.exe"
if exist "%VPY%" goto have_venv
echo Creating virtual environment in .venv ...
%PY% -m venv .venv
if errorlevel 1 goto venv_failed
if not exist "%VPY%" goto venv_failed
:have_venv

rem ---- 3. Libraries ----
"%VPY%" scripts\deps_ok.py
if errorlevel 1 goto install_deps
echo Libraries already installed.
goto run

:install_deps
echo Installing libraries into .venv (first run takes a minute) ...
"%VPY%" -m pip install --upgrade pip
if errorlevel 1 goto install_failed
"%VPY%" -m pip install -e .
if errorlevel 1 goto install_failed
"%VPY%" scripts\deps_ok.py --write
"%VPY%" scripts\deps_ok.py
if errorlevel 1 goto install_failed
echo Libraries installed.

rem ---- 4. Run ----
:run
if "%AUTOBOT_NO_DASHBOARD%"=="1" goto run_bot
start "autobot dashboard" "%~dp0.venv\Scripts\autobot.exe" dashboard
if "%AUTOBOT_NO_BROWSER%"=="1" goto run_bot
rem Give the dashboard a few seconds to start (ping works even without a console for input).
ping -n 4 127.0.0.1 >nul
start "" http://127.0.0.1:8000

:run_bot
echo Starting the bot. Press Ctrl+C to stop. Close the "autobot dashboard" window to stop the dashboard.
".venv\Scripts\autobot.exe" run %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo The bot stopped with exit code %RC%. If it could not reach the price source, try: start.bat --simulate
    goto fail_rc
)
goto end

:venv_failed
echo Could not create the virtual environment in .venv.
goto fail

:install_failed
echo Installing the libraries failed. Check your internet connection and the messages above.
goto fail

:fail
set "RC=1"
:fail_rc
if not "%AUTOBOT_NONINTERACTIVE%"=="1" pause
endlocal & exit /b %RC%

:end
endlocal & exit /b 0

rem ---- helper: set PY if the given command is Python 3.10+ ----
:try_python
%* -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
if errorlevel 1 exit /b 1
set "PY=%*"
exit /b 0
