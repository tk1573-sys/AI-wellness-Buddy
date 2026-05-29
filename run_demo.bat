@echo off
setlocal

set "ROOT=%~dp0"
set "BACKEND_HEALTH=http://localhost:8000/health"

echo [INFO] Starting backend...
start "AI Wellness Buddy Backend" cmd /k "cd /d \"%ROOT%backend\" && set DEMO_MODE=true && python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload"

echo [INFO] Waiting for backend health...
set /a ATTEMPTS=0
:wait_loop
set /a ATTEMPTS+=1
powershell -NoProfile -Command "try { $r=Invoke-WebRequest -UseBasicParsing '%BACKEND_HEALTH%'; if($r.StatusCode -eq 200){ exit 0 } else { exit 1 } } catch { exit 1 }"
if %ERRORLEVEL%==0 goto backend_ready
if %ATTEMPTS% GEQ 60 (
  echo [ERROR] Backend did not become healthy in time.
  exit /b 1
)
timeout /t 2 /nobreak >nul
goto wait_loop

:backend_ready
echo [INFO] Backend is healthy.
echo [INFO] Starting frontend...
start "AI Wellness Buddy Frontend" cmd /k "cd /d \"%ROOT%frontend\" && if not exist node_modules npm install && set NEXT_PUBLIC_BACKEND_URL=http://localhost:8000 && npm run dev"

echo [INFO] Opening browser...
start "" "http://localhost:3000"

echo [INFO] Demo mode is running.
