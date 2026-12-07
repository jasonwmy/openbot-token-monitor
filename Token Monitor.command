#!/bin/bash
# Token Monitor (macOS) — starts the dashboard server if needed, runs one
# collection pass, then opens the dashboard in your browser.
# The server keeps running after this window closes. Stop it with:
#   kill $(lsof -ti tcp:8799)   (or the port you set in config.json)
APP="$(cd "$(dirname "$0")" && pwd)"
PORT=8799
[ -f "$APP/config.json" ] && PORT=$(python3 -c "import json;print(json.load(open('$APP/config.json')).get('port',8799))" 2>/dev/null || echo 8799)
URL="http://localhost:$PORT"

mkdir -p "$APP/data"
if [ ! -f "$APP/config.json" ]; then
  cp "$APP/config.example.json" "$APP/config.json"
  echo "Created config.json from the example — edit it to add your apps."
fi

if curl -s -o /dev/null --max-time 2 "$URL/api/health"; then
  echo "Token Monitor already running."
else
  echo "Starting Token Monitor server..."
  nohup python3 "$APP/app/monitor_server.py" >> "$APP/data/server.log" 2>&1 </dev/null &
  for i in $(seq 1 20); do
    curl -s -o /dev/null --max-time 1 "$URL/api/health" && break
    sleep 0.5
  done
  echo "Server started (it keeps running after this window closes)."
fi

nohup python3 "$APP/app/monitor_watch.py" > "$APP/data/watch-launch.log" 2>&1 </dev/null &
open "$URL"
