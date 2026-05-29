@echo off
setlocal
cd /d "%~dp0backend"
if not exist ".env" (
  echo [INFO] backend\.env not found. Copy backend\.env.example to backend\.env and configure it.
)
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
