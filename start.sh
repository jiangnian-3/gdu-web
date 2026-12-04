#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
APP_DIR="$(cd "$(dirname "$0")" && pwd)"
PORT=8001
PID_FILE="$HOME/.cache/gdu-web/server.pid"
mkdir -p "$(dirname "$PID_FILE")"
if command -v lsof >/dev/null 2>&1; then
  EXISTING="$(lsof -tiTCP:${PORT} -sTCP:LISTEN 2>/dev/null || true)"
  if [ -n "$EXISTING" ]; then
    echo "gdu-web is already listening on 127.0.0.1:${PORT} (PID ${EXISTING%%$'\n'*})"
    exit 0
  fi
fi
cd "$APP_DIR"
if [ "${1:-}" = "--foreground" ]; then
  exec python "$APP_DIR/app.py"
fi
nohup python "$APP_DIR/app.py" >> "$HOME/.cache/gdu-web/server.log" 2>&1 &
PID=$!
printf '%s\n' "$PID" > "$PID_FILE"
for _ in $(seq 1 40); do
  if curl -fsS -o /dev/null http://127.0.0.1:${PORT}/; then
    echo "gdu-web started: http://127.0.0.1:${PORT} (PID ${PID})"
    exit 0
  fi
  if ! kill -0 "$PID" 2>/dev/null; then
    echo "gdu-web failed to start; see $HOME/.cache/gdu-web/server.log" >&2
    exit 1
  fi
  sleep 0.25
done
echo "gdu-web is starting; check $HOME/.cache/gdu-web/server.log" >&2
exit 1
