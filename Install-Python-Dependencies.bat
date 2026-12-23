@echo off
cd /d "%~dp0"
echo This installs Pillow only into this project's .venv from official PyPI.
echo It does not install camera drivers, open the camera, or need elevation.
set /p "answer=Type INSTALL to continue: "
if /i not "%answer%"=="INSTALL" exit /b 0
if not exist ".venv\Scripts\python.exe" py -3.12 -m venv .venv
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install --index-url https://pypi.org/simple -r requirements.txt
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -X utf8 check_setup.py
pause
exit /b 0
:failed
echo Setup incomplete. See README; do not disable Windows protection.
pause
exit /b 1
