@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".build-venv\Scripts\python.exe" (
    python -m venv .build-venv
    if errorlevel 1 exit /b 1
)
set "BUILD_PY=.build-venv\Scripts\python.exe"
"%BUILD_PY%" -m pip install --index-url https://pypi.org/simple --only-binary=:all: -r requirements-build.txt
if errorlevel 1 exit /b 1
"%BUILD_PY%" -m unittest -q
if errorlevel 1 exit /b 1
"%BUILD_PY%" -m PyInstaller --noconfirm --clean --noupx --onefile --windowed --icon "icons\SENTRY.ico" --name SENTRY --add-data "icons;icons" quota.py
if errorlevel 1 exit /b 1
if not exist "dist\SENTRY.exe" exit /b 1
powershell.exe -NoProfile -File "packaging\Test-Standalone.ps1" -Exe "dist\SENTRY.exe"
if errorlevel 1 exit /b 1
"%BUILD_PY%" packaging\release_assets.py "dist\SENTRY.exe"
if errorlevel 1 exit /b 1
echo Built and checked: "%CD%\dist\SENTRY.exe"
exit /b 0
