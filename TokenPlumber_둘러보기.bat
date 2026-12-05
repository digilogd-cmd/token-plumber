@echo off
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
  echo Python is not installed on this PC.
  echo Install it from https://www.python.org/downloads/ ^(check "Add python.exe to PATH"^) and run this file again.
  pause
  exit /b 1
)
python plumber_server.py --demo %*
if errorlevel 1 pause
