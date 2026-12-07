@echo off
cd /d "%~dp0"
if not defined APP_PORT set "APP_PORT=5100"
if not exist .venv\Scripts\python.exe python -m venv .venv
if errorlevel 1 goto end
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto end
.venv\Scripts\python.exe setup_models.py --face
if errorlevel 1 goto end
.venv\Scripts\python.exe app.py
:end
pause
