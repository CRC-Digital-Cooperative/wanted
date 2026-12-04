@echo off
setlocal
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo Python was not found. Install Python 3.9 or newer from
    echo https://www.python.org/downloads/
    echo and check "Add python.exe to PATH" in the installer.
    pause
    exit /b 1
)

if not exist config.ini (
    echo First time? Open the address below and finish setup under Settings.
    echo ^(No need to edit config.ini by hand; the app writes it for you.^)
    echo.
)

echo Starting Wanted at http://127.0.0.1:8787/
echo Leave this window open. Press Ctrl+C to stop.
echo.
python plex_wanted.py
if errorlevel 1 (
    echo.
    echo The app exited with an error. Check the message above.
    pause
)
