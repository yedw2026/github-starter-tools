@echo off
rem GitHub Steward - GUI launcher (opens standalone app window)
setlocal
where pythonw >nul 2>nul
if %errorlevel%==0 (
  start "" pythonw "%~dp0app.py"
) else (
  echo Python not found. Please install Python 3.8+ and add it to PATH.
  pause
)
exit /b
