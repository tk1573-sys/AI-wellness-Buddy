# AI Wellness Buddy — Localhost Setup (Final Demo)

## 1) Prerequisites
- Python 3.11+ (recommended 3.12)
- Node.js 20+
- npm 10+

## 2) Clone and open project
```bash
git clone https://github.com/tk1573-sys/AI-wellness-Buddy.git
cd AI-wellness-Buddy
```

## 3) Backend setup (SQLite + Demo mode ready)
```bash
cd backend
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

Set these values in `backend/.env`:
```env
SECRET_KEY=change_this_to_any_long_random_value
ENV=development
DEMO_MODE=true
DATABASE_URL=sqlite+aiosqlite:///./wellness.db
LLM_PROVIDER=gemini
GEMINI_API_KEY=your_real_key
GEMINI_MODEL=gemini-1.5-flash
```

Start backend:
```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

## 4) Frontend setup
```bash
cd frontend
npm install
cp .env.example .env.local
```

Set in `frontend/.env.local`:
```env
NEXT_PUBLIC_BACKEND_URL=http://localhost:8000
```

Start frontend:
```bash
npm run dev
```

## 5) Windows one-click scripts
- `run_backend.bat`
- `run_frontend.bat`
- `run_demo.bat` (starts backend, waits for health, starts frontend, opens browser)

## 6) Demo credentials (auto-seeded when `DEMO_MODE=true`)
- Email: `demo@wellness.local`
- Password: `Demo@12345`
- Username: `demo_user`

## 7) Verify required endpoints
- `GET http://localhost:8000/health`
- `GET http://localhost:8000/health/full`
- `POST http://localhost:8000/api/v1/auth/signup`
- `POST http://localhost:8000/api/v1/auth/login`
- `POST http://localhost:8000/api/v1/chat`
- `POST http://localhost:8000/api/v1/predict`

## 8) Troubleshooting
- **Gemini not responding**: check `GEMINI_API_KEY`, `GEMINI_MODEL`, `LLM_PROVIDER=gemini`, and backend logs.
- **401 after login**: ensure frontend and backend both use `localhost` (not mixed with `127.0.0.1`).
- **Frontend cannot reach backend**: ensure `NEXT_PUBLIC_BACKEND_URL=http://localhost:8000`.
- **No demo data visible**: ensure `DEMO_MODE=true`, then restart backend and check startup logs for demo seed completion.
- **SQLite file not created**: ensure backend runs from `/backend` directory and `DATABASE_URL=sqlite+aiosqlite:///./wellness.db`.
