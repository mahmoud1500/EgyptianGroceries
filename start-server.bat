@echo off
REM Start the marketplace server — just double-click this file.
REM Uses the SQLite database file and auto-reload (save a file, refresh the browser).
REM --no-proxy-headers is load-bearing for the rate limiter: uvicorn's default
REM trusts a loopback peer (app/ratelimit.py reads X-Forwarded-For itself).
REM Do not drop it.
set "DATABASE_URL=sqlite:///./app.db"
cd /d "%~dp0backend"
if exist "%~dp0.venv\Scripts\uvicorn.exe" (
    "%~dp0.venv\Scripts\uvicorn.exe" app.main:app --reload --no-proxy-headers
) else (
    uvicorn app.main:app --reload --no-proxy-headers
)
