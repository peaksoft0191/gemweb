@echo off
setlocal
"%~dp0..\gemini_webapi\.venv\Scripts\python.exe" -I -X utf8 "%~dp0..\gemweb.py" headless-setup
set "status=%ERRORLEVEL%"
echo.
pause
exit /b %status%
