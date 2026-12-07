#!/bin/bash
# Aegis — one command runs the whole system (gateway + API + dashboard).
# No external services. Open http://127.0.0.1:8000 after it starts.

# Get the directory where this script is located
SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"

# Change to backend directory
cd "$SCRIPT_DIR/backend"

# Run uvicorn
python3 -m uvicorn main:app --host 127.0.0.1 --port 8000
