@echo off
cd /d "%~dp0"
if not exist "osmo-client-1.7.0\osmo_client.py" (
  echo Missing upstream Osmo Client 1.7.0. See README.
  pause
  exit /b 1
)
if not exist ".osmo-venv\Scripts\python.exe" (
  echo Missing separate Osmo Client Python environment. See README.
  pause
  exit /b 1
)
if not exist Photos mkdir Photos
pushd "osmo-client-1.7.0"
"%~dp0.osmo-venv\Scripts\python.exe" osmo_client.py --off --no-delete --downloads "%~dp0Photos"
popd
if errorlevel 1 pause
