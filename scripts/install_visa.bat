@echo off
echo Installing NI-VISA via winget...
winget install -e --id NI.ni-visa --silent --accept-package-agreements --accept-source-agreements
echo NI-VISA installation complete.
pause
