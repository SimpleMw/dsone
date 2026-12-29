@echo off
setlocal
rem ================================================================
rem  dsone unified restart entry (ASCII only, no pause, no taskkill)
rem  Works from double-click AND from agent bash: never blocks.
rem  State: D:\project\dsone\logs\restart_state_4466.json
rem ================================================================
set "PY=D:\soft\miniconda\envs\myenv\python.exe"
set "CTL=D:\project\dsone\dsone_ctl.py"
set "PORT=4466"
set "TOKEN=2233"

echo dsone restart %date% %time%
echo Waiting for in-flight turns and the new instance...
"%PY%" "%CTL%" restart --port %PORT% --token %TOKEN% --wait 30 --timeout 240
set "RC=%ERRORLEVEL%"
echo ExitCode=%RC%
echo Log: D:\project\dsone\logs\restart_watchdog.log
exit /b %RC%
