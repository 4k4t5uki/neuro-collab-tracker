@echo off
rem Double-click to launch the Neuro & Evil Collab Tracker app (uses the project's E: environment).
cd /d "%~dp0"
if exist ".venv\python.exe" (
  ".venv\python.exe" app.py --open %*
) else (
  python app.py --open %*
)
pause
