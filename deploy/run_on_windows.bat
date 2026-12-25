@echo off
REM Runs the bot on this Windows PC and restarts it if it ever stops.
REM Use this until the cloud server is ready (the PC must stay on and awake).
cd /d "%~dp0.."
:loop
echo [%date% %time%] starting Options Signal Board...
python dashboard\app.py
echo [%date% %time%] bot stopped - restarting in 10 seconds
timeout /t 10 /nobreak >nul
goto loop
