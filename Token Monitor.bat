@echo off
rem Token Monitor (Windows) - starts the dashboard server if needed, runs one
rem collection pass, then opens the dashboard in your browser.
rem The server runs in a minimized window; closing that window stops the dashboard.
setlocal
set "APP=%~dp0"
if "%APP:~-1%"=="\" set "APP=%APP:~0,-1%"
set "PORT=8799"

cd /d "%APP%"
if not exist "data" mkdir "data"
if not exist "config.json" (
  copy "config.example.json" "config.json" >nul
  echo Created config.json from the example - edit it to add your apps.
)

for /f "usebackq delims=" %%p in (`python -c "import json;print(json.load(open(r'%APP%\config.json')).get('port',8799))"`) do set "PORT=%%p"
set "URL=http://127.0.0.1:%PORT%"

curl -s -o nul --max-time 2 "%URL%/api/health" >nul 2>&1
if %errorlevel%==0 (
  echo Token Monitor already running.
  goto open
)

echo Starting Token Monitor server...
start "Token Monitor server" /min cmd /c "python app\monitor_server.py 1>>data\server.log 2>&1"
set /a tries=0

:waitloop
curl -s -o nul --max-time 1 "%URL%/api/health" >nul 2>&1
if %errorlevel%==0 goto serverup
set /a tries+=1
if %tries% geq 20 (
  echo Server did not come up - see data\server.log
  goto open
)
timeout /t 1 /nobreak >nul
goto waitloop

:serverup
echo Server started. A minimized window keeps it running; closing it stops the dashboard.

:open
start "Token Monitor watch" /min cmd /c "python app\monitor_watch.py 1>data\watch.log 2>&1"
start "" "%URL%"
endlocal
