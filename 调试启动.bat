@echo off
rem Debug launcher: keeps console visible to show messages/errors
set "PY="
for %%P in (python.exe) do set "PY=%%~$PATH:P"
if not defined PY (
  for /d %%D in ("%USERPROFILE%\AppData\Local\Programs\Python\Python*") do (
    if exist "%%D\python.exe" set "PY=%%D\python.exe"
  )
)
if not defined PY (
  for /d %%D in ("C:\Python*") do (
    if exist "%%D\python.exe" set "PY=%%D\python.exe"
  )
)
if not defined PY (
  for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\python\versions\*") do (
    if exist "%%D\python.exe" set "PY=%%D\python.exe"
  )
)
if defined PY (
  "%PY%" "%~dp0app.py"
) else (
  echo Python not found. Please install Python 3.8+ and add it to PATH.
)
pause
