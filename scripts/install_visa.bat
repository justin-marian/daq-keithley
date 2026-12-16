@echo off
REM Optional: install NI-VISA from https://www.ni.com/en/support/downloads/download.ni-visa.html
REM Use ResourceManager("@ivi") with NI-VISA.
REM Do not replace the NI USB driver with Zadig if using NI-VISA.
setlocal

cd /d "%~dp0"'

where uv >nul 2>&1
if errorlevel 1 (
    powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
    if errorlevel 1 exit /b 1
)

set "PATH=%USERPROFILE%\.local\bin;%PATH%"
uv python install 3.12 || exit /b 1

if not exist .venv uv venv --python 3.12 || exit /b 1

uv pip install --python .venv\Scripts\python.exe pyvisa pyvisa-py pyusb libusb-package psutil zeroconf || exit /b 1

echo For USB, bind only the DAQ6510 to WinUSB using Zadig if needed.
echo https://zadig.akeo.ie/
echo TCP/IP requires no USB driver.

.venv\Scripts\python.exe -c "import libusb_package, usb.backend.libusb1; b=libusb_package.get_libusb1_backend(); print('libusb available:', b is not None)"
echo Installation complete.
