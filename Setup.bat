@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"
title Spotify Mini Bar Setup ^& Launcher

:: ============================================================
:: 1. DETECT EXISTING PYTHON INSTALLATION
:: ============================================================
set "PYCMD="

:: Check if python is in PATH and is functional
where python >nul 2>nul
if %ERRORLEVEL% equ 0 (
    python -c "import sys; sys.exit(0)" >nul 2>nul
    if !ERRORLEVEL! equ 0 (
        set "PYCMD=python"
        goto found_python
    )
)

:: Check if Python Launcher (py) is available
where py >nul 2>nul
if %ERRORLEVEL% equ 0 (
    py -3 -c "import sys; sys.exit(0)" >nul 2>nul
    if !ERRORLEVEL! equ 0 (
        set "PYCMD=py -3"
        goto found_python
    )
    py -c "import sys; sys.exit(0)" >nul 2>nul
    if !ERRORLEVEL! equ 0 (
        set "PYCMD=py"
        goto found_python
    )
)

:: Scan standard installation directories
for %%D in (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
    "C:\Program Files\Python313\python.exe"
    "C:\Program Files\Python312\python.exe"
    "C:\Program Files\Python311\python.exe"
    "C:\Program Files\Python310\python.exe"
    "C:\Python312\python.exe"
    "C:\Python311\python.exe"
) do (
    if exist "%%~D" (
        "%%~D" -c "import sys; sys.exit(0)" >nul 2>nul
        if !ERRORLEVEL! equ 0 (
            set "PYCMD=%%~D"
            goto found_python
        )
    )
)

:: Search through Windows Registry
for /f "usebackq delims=" %%P in (`powershell -NoProfile -ExecutionPolicy Bypass -Command "@(Get-ItemProperty 'HKCU:\Software\Python\PythonCore\*\InstallPath', 'HKLM:\Software\Python\PythonCore\*\InstallPath' -ErrorAction SilentlyContinue | Select-Object -ExpandProperty ExecutablePath) | Where-Object { Test-Path $_ } | Select-Object -First 1" 2^>nul`) do (
    if exist "%%~P" (
        "%%~P" -c "import sys; sys.exit(0)" >nul 2>nul
        if !ERRORLEVEL! equ 0 (
            set "PYCMD=%%~P"
            goto found_python
        )
    )
)

:: ============================================================
:: 2. PYTHON NOT DETECTED - AUTOMATIC SILENT INSTALLATION
:: ============================================================
echo.
echo ====================================================================
echo   [!] Python not found. Starting automatic setup of Python 3.11
echo       for Spotify Mini Bar. Please wait...
echo ====================================================================
echo.

:: Method A: Try installing via Windows Package Manager (winget)
where winget >nul 2>nul
if %ERRORLEVEL% equ 0 (
    echo [*] Installing Python via winget...
    winget install -e --id Python.Python.3.11 --override "/passive InstallAllUsers=0 PrependPath=1 Include_pip=1" --accept-package-agreements --accept-source-agreements
)

:: Rescan after winget
for %%D in (
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "C:\Program Files\Python311\python.exe"
) do (
    if exist "%%~D" (
        set "PYCMD=%%~D"
        goto found_python
    )
)

:: Method B: Download and run official Python installer directly
set "PY_INSTALLER=%TEMP%\python_installer.exe"
echo [*] Downloading official Python installer...
curl -L -f -s -S "https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe" -o "%PY_INSTALLER%"

if not exist "%PY_INSTALLER%" (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.11.9/python-3.11.9-amd64.exe' -OutFile '%PY_INSTALLER%'" >nul 2>nul
)

if exist "%PY_INSTALLER%" (
    echo [*] Installing Python in background (PrependPath=1, Include_pip=1)...
    "%PY_INSTALLER%" /passive InstallAllUsers=0 PrependPath=1 Include_pip=1 SimpleInstall=1
    del /f /q "%PY_INSTALLER%" >nul 2>nul
)

:: Rescan after installer
for %%D in (
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "C:\Program Files\Python311\python.exe"
) do (
    if exist "%%~D" (
        set "PYCMD=%%~D"
        goto found_python
    )
)

where python >nul 2>nul
if %ERRORLEVEL% equ 0 (
    set "PYCMD=python"
    goto found_python
)

echo.
echo ====================================================================
echo   [ERROR] Automatic Python installation could not be completed!
echo ====================================================================
echo   Please download Python from: https://www.python.org/downloads
echo   and make sure to check "Add python.exe to PATH" during installation.
echo ====================================================================
pause
exit /b 1

:: ============================================================
:: 3. PYTHON DETECTED - VERIFY PACKAGES & LAUNCH
:: ============================================================
:found_python
:: Resolve exact absolute paths for python and pythonw
for /f "usebackq delims=" %%I in (`!PYCMD! -c "import sys; print(sys.executable)" 2^>nul`) do set "FULL_PYTHON=%%I"
for /f "usebackq delims=" %%I in (`!PYCMD! -c "import sys, os; print(os.path.join(os.path.dirname(sys.executable), 'pythonw.exe'))" 2^>nul`) do set "FULL_PYTHONW=%%I"

if not exist "!FULL_PYTHONW!" set "FULL_PYTHONW=!FULL_PYTHON!"

:: Test if required packages are installed
!PYCMD! -c "import PyQt6, pycaw, winrt.windows.media.control" >nul 2>nul
if !ERRORLEVEL! neq 0 (
    echo.
    echo [*] First time setup: Installing required libraries, please wait...
    !PYCMD! -m pip install -r "app\requirements.txt" --only-binary :all: --no-warn-script-location --disable-pip-version-check
)

:: Generate Desktop and Folder shortcuts with icon
powershell -NoProfile -ExecutionPolicy Bypass -File "app\make_shortcut.ps1" >nul 2>nul

:: Launch Spotify Mini Bar silently in the background
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process '!FULL_PYTHONW!' -ArgumentList 'spotify_bar.py' -WorkingDirectory (Join-Path (Get-Location) 'app') -WindowStyle Hidden"
exit
