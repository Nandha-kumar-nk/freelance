@echo off
setlocal
cd /d "%~dp0"
if not defined APP_PORT set "APP_PORT=5100"

if not exist ".venv\Scripts\python.exe" (
    echo [Sentinel] Virtual environment not found at .venv\Scripts\python.exe
    echo [Sentinel] Please ensure Python 3.11 64-bit is installed and run setup first.
    pause
    exit /b 1
)

echo ========================================================
echo   SENTINEL - AI Surveillance ^& Security Robot
echo   Listening on http://127.0.0.1:%APP_PORT% (localhost only)
echo ========================================================
echo.

start "" "http://127.0.0.1:%APP_PORT%"
".venv\Scripts\python.exe" app.py
if errorlevel 1 (
    echo.
    echo [Sentinel] Server exited with an error. Check the output above.
    pause
)
endlocal
