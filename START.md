# Running Aegis on Any System

## Quick Start

### Windows
Double-click `run.bat` or open Command Prompt in this folder and run:
```
run.bat
```

### Mac / Linux
Open Terminal in this folder and run:
```
chmod +x run.sh
./run.sh
```

Both will start the system on `http://127.0.0.1:8000`

---

## System Requirements

- **Python 3.8+** installed and in your PATH
  - Windows: Download from [python.org](https://www.python.org/) or use Windows Store
  - Mac: `brew install python3` or download from [python.org](https://www.python.org/)
  - Linux: `sudo apt install python3 python3-pip` (Ubuntu/Debian) or equivalent for your distro

- **No external services needed** — everything runs locally
  - Backend API serves on 127.0.0.1:8000
  - SQLite database included
  - Frontend assets bundled

---

## What Each Script Does

Both `run.bat` (Windows) and `run.sh` (Mac/Linux) do the same thing:
1. Navigate to the `backend/` folder
2. Start the Python backend with uvicorn
3. Serve the web UI at http://127.0.0.1:8000

---

## When It's Ready

You'll see output like:
```
Uvicorn running on http://127.0.0.1:8000
```

At that point:
1. Open http://127.0.0.1:8000 in your browser
2. Log in with demo credentials:
   - **Finance approver**: `approver` / `approve123`
   - **Fleet operator**: `ops` / `ops123`
3. See [DEMO.md](DEMO.md) for the full demo script

---

## Troubleshooting

**"Python command not found"**
- Windows: Ensure Python is in PATH. Reinstall Python and check "Add Python to PATH"
- Mac/Linux: Use `python3` instead of `python`, or create an alias: `alias python=python3`

**"Port 8000 already in use"**
- Kill the existing process or change the port in the startup script

**"Module not found" (like `fastapi`, `uvicorn`)**
- Install the dependencies from this folder (the one holding `run.bat`):
  `pip install -r requirements.txt`, or `pip3` on Mac/Linux

**Still having issues?**
- Restart the terminal/command prompt and try again
- Check that you have write permissions in this folder

---

## For the Demo

See [DEMO.md](DEMO.md) for the full demo script including:
- Setup instructions
- Step-by-step script (4 minutes)
- How to reset and replay
- Troubleshooting during live demo

---

## What's Running

- **Frontend**: operator console + customer screen, served by the backend
  (no build step: vanilla JS with Tailwind and Chart.js vendored in)
- **Backend**: FastAPI gateway with real decision logic
- **Database**: SQLite, written to `backend/aegis.db`. Delete that file to
  start from a clean seed. Postgres is used in deployment via
  `AEGIS_DATABASE_URL`; the local demo needs nothing set.
- **No cloud services**: everything works offline after startup

Open http://127.0.0.1:8000 when the startup message appears.
