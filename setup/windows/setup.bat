@echo off
rem Make the Myo bridge's virtual environment on Windows 10 or 11 and check the machine.
rem Double-click it, or from a Command Prompt:  setup\windows\setup.bat
rem Needs Python 3.13 or later from python.org (its "py" launcher is used).
setlocal
cd /d "%~dp0\..\.."

where py >nul 2>nul
if errorlevel 1 (
    echo The "py" launcher was not found. Install Python 3.13 or later from https://www.python.org/downloads/windows/
    echo and run this again.
    goto end
)
py -3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 13) else 1)"
if errorlevel 1 (
    echo The newest Python found is older than 3.13. On Windows the bridge needs 3.13 or later: older versions
    echo time packets in 15.6 ms steps. Install it from https://www.python.org/downloads/windows/ and run this again.
    goto end
)

if not exist .venv\Scripts\python.exe (
    py -3 -m venv .venv
    if errorlevel 1 goto end
)
.venv\Scripts\python -m pip install -q --upgrade pip
.venv\Scripts\python -m pip install -q -r requirements.txt
if errorlevel 1 goto end
.venv\Scripts\python -m bridge doctor
echo.
echo Start:  .venv\Scripts\python -m bridge start      (from %CD%)

:end
echo.
pause
endlocal
