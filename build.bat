@echo off
echo Building Background Music Player...

:: Check if Python is installed
python --version >nul 2>&1
if errorlevel 1 (
    echo Python is not installed! Please install Python first.
    exit /b 1
)

:: Check if PyInstaller is installed
python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    echo Installing PyInstaller...
    python -m pip install pyinstaller
    if errorlevel 1 exit /b 1
)

:: Clean previous build
if exist "dist" rmdir /s /q "dist"
if exist "build" rmdir /s /q "build"

:: Build the application
echo Building application...
python -m PyInstaller --clean --onefile --windowed --icon=icon.png --add-data "icon.png;." main.py
if errorlevel 1 (
    echo Build failed!
    exit /b 1
)

echo Build completed! Check the dist folder for the executable.
