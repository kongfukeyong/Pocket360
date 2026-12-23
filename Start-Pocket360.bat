@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -X utf8 "Pocket360-Control\dashboard.py" %*
) else (
  py -3.12 -X utf8 "Pocket360-Control\dashboard.py" %*
)
if errorlevel 1 pause
