@echo off
REM Starts the Nifty dashboard server and opens it in your default browser.
cd /d "%~dp0"
start "" http://127.0.0.1:8050
python server.py
pause
