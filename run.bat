@echo off
REM Aegis — one command runs the whole system (gateway + API + dashboard).
REM No external services. Open http://127.0.0.1:8000 after it starts.
cd /d "%~dp0backend"
python -m uvicorn main:app --host 127.0.0.1 --port 8000
