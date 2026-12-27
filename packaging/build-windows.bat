@echo off
setlocal
cd /d "%~dp0\.."

echo Builds the Windows application bundle locally. It does not sign the executable.
echo Python 3.13 x64 and an internet connection are required for the first build.
echo Detailed output is saved to build-windows.log.
echo.

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%CD%\packaging\build-windows.ps1"
set "BUILD_EXIT_CODE=%ERRORLEVEL%"
echo.
echo This window will stay open so you can read the result.
pause
exit /b %BUILD_EXIT_CODE%
