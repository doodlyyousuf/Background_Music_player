@echo off
echo Building MSI Installer...

set "WIX_BIN=C:\Program Files (x86)\WiX Toolset v3.11\bin"
if not exist "%WIX_BIN%\candle.exe" (
    echo WiX Toolset v3.11 not found at "%WIX_BIN%".
    exit /b 1
)

if not exist "dist\main.exe" (
    echo dist\main.exe not found! Run build.bat first.
    exit /b 1
)

:: Build the MSI
echo Building MSI package...
"%WIX_BIN%\candle.exe" product.wxs
if errorlevel 1 exit /b 1

"%WIX_BIN%\light.exe" -ext WixUIExtension -out BackgroundMusicPlayer.msi product.wixobj
if errorlevel 1 exit /b 1

echo MSI build completed! Check for BackgroundMusicPlayer.msi
