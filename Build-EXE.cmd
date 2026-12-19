@echo off
setlocal
cd /d "%~dp0" || exit /b 1
if not exist ".build-venv\Scripts\python.exe" (
    python -m venv .build-venv
    if errorlevel 1 exit /b 1
)
set "BUILD_PY=.build-venv\Scripts\python.exe"
"%BUILD_PY%" -m pip show pyinstaller >nul 2>&1
if errorlevel 1 (
    echo Installing PyInstaller from PyPI in the local build environment...
    "%BUILD_PY%" -m pip install --index-url https://pypi.org/simple "pyinstaller>=6.12,<7"
    if errorlevel 1 exit /b 1
)
"%BUILD_PY%" -m unittest -q
if errorlevel 1 exit /b 1
"%BUILD_PY%" -m PyInstaller --noconfirm --clean --onefile --windowed --icon "icons\SENTRY.ico" --name SENTRY --add-data "icons:icons" quota.py
if errorlevel 1 exit /b 1
if not exist "dist\SENTRY.exe" exit /b 1
echo Built: "%CD%\dist\SENTRY.exe"
exit /b 0
