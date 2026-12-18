@echo off
setlocal
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  py -3 -m venv .venv
  if errorlevel 1 goto error
)
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto error
if not exist .env (
  copy .env.example .env >nul
  echo Created .env. Edit it and set SMSGate and dashboard credentials, then run this file again.
  notepad .env
  exit /b 0
)
.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8789
exit /b 0
:error
echo Setup failed. Install Python 3.10+ and ensure the py launcher is available.
pause
exit /b 1
