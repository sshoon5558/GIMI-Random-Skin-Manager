@echo off
setlocal
cd /d "%~dp0"
python -u build_windows.py
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" echo BUILD FAILED. Review the console messages.
pause
exit /b %RC%
