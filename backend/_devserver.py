"""Preview-only launcher. run.bat and the demo always use a fixed 127.0.0.1:8000;
this script exists so the Claude Code preview tooling can hand it a different
free port via $PORT when 8000 is already taken by another session's server,
without touching the real entry point."""
import os

import uvicorn

if __name__ == "__main__":
    uvicorn.run("main:app", host="127.0.0.1", port=int(os.environ.get("PORT", 8000)))
