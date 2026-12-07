@echo off
REM Launch the real agent worker fleet against a running gateway.
REM Start the gateway first (run.bat), then this in a second terminal.
REM Set ANTHROPIC_API_KEY beforehand to have the agents reason with Claude.
cd /d "%~dp0"
python agents\fleet.py
