@echo off
setlocal
cd /d "%~dp0frontend"
if not exist "node_modules" (
  echo [INFO] Installing frontend dependencies...
  npm install
)
npm run dev
