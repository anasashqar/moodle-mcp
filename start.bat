@echo off
cd /d "%~dp0"
set HOST=127.0.0.1
set PORT=8765
set OPEN_UI=1
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%~dp0..\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=%APPDATA%\uv\tools\moodle-student-mcp\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -B server.py
pause
