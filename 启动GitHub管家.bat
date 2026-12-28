@echo off
rem GitHub Steward - GUI launcher (opens standalone app window)
setlocal
set "PYW="
for %%P in (pythonw.exe) do set "PYW=%%~$PATH:P"
if not defined PYW (
  for /d %%D in ("%USERPROFILE%\AppData\Local\Programs\Python\Python*") do (
    if exist "%%D\pythonw.exe" set "PYW=%%D\pythonw.exe"
  )
)
if not defined PYW (
  for /d %%D in ("C:\Python*") do (
    if exist "%%D\pythonw.exe" set "PYW=%%D\pythonw.exe"
  )
)
if not defined PYW (
  for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do (
    if exist "%%D\pythonw.exe" set "PYW=%%D\pythonw.exe"
  )
)
if defined PYW (
  start "" "%PYW%" "%~dp0app.py"
) else (
  echo Python not found. Please install Python 3.8+ and add it to PATH.
  pause
)
exit /b
