@echo off
REM Builds BlinkyBot.exe. Run this in the folder that has App.py, PPCS_API.dll
REM and (optional) ffmpeg.exe.  It MUST use 32-bit Python 3.12 (the DLL is 32-bit).
setlocal
py -3.12-32 -m pip install --upgrade pyinstaller pillow pygame sounddevice numpy opencv-python
if errorlevel 1 goto :fail

set ADD=--add-binary "PPCS_API.dll;."
if exist ffmpeg.exe set ADD=%ADD% --add-binary "ffmpeg.exe;."

py -3.12-32 -m PyInstaller --noconfirm --clean --onefile --windowed --name BlinkyBot %ADD% App.py
if errorlevel 1 goto :fail

echo.
echo Done: dist\BlinkyBot.exe
goto :eof
:fail
echo.
echo Build failed - read the error above.
exit /b 1
