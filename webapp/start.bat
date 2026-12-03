@echo off
rem start.bat - start the Pocket Swap web app on Windows (double-click it).
cd /d "%~dp0"
where py >nul 2>nul && (py -3 serve.py & goto :end)
where python >nul 2>nul && (python serve.py & goto :end)
echo Python 3 is needed: https://www.python.org/downloads/
:end
pause
