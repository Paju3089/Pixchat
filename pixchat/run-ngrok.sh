#!/usr/bin/env bash
# Share PixChat over the internet through an ngrok HTTPS link.
#   PIXCHAT_PIN='long-family-passphrase' ./run-ngrok.sh
#   NGROK_URL=your-name.ngrok-free.app PIXCHAT_PIN='...' ./run-ngrok.sh   → fixed address (free static domain)
#
# Safe defaults for a public link:
#   - the server listens on 127.0.0.1 only, so other devices on the same Wi-Fi (café, hotel) cannot reach it;
#     only ngrok can.
#   - a PIN of at least 8 characters is required; wrong guesses are rate-limited by the app.
# Stop with Ctrl+C: this closes the link and the server together.
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8000}"

if ! command -v ngrok >/dev/null; then
  echo "ngrok is not installed: brew install ngrok"; exit 1
fi
NGROK_CFG="$HOME/Library/Application Support/ngrok/ngrok.yml"
if [ -z "${NGROK_AUTHTOKEN:-}" ] && ! grep -qs "authtoken" "$NGROK_CFG"; then
  echo "ngrok has no account token yet. Sign up at https://dashboard.ngrok.com, then run:"
  echo "  ngrok config add-authtoken <your-token>"
  exit 1
fi
PIXCHAT_PIN="${PIXCHAT_PIN:-}"
if [ "${#PIXCHAT_PIN}" -lt 8 ]; then
  echo "A public link needs a PIN of at least 8 characters, e.g.:"
  echo "  PIXCHAT_PIN='sunny-mango-42' ./run-ngrok.sh"
  exit 1
fi
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port $PORT is already in use (is ./run.sh still running?). Stop it first."; exit 1
fi

export PIXCHAT_PIN
caffeinate -i uv run uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --log-level warning &
SERVER=$!
trap 'kill $SERVER 2>/dev/null; wait $SERVER 2>/dev/null' EXIT INT TERM

for _ in $(seq 1 40); do
  curl -fs "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1 && break
  sleep 0.5
done

echo ""
echo "  PixChat is up on this Mac only. Opening the ngrok link…"
echo "  Share the https://… 'Forwarding' address below, and the PIN, with your family."
echo ""
if [ -n "${NGROK_URL:-}" ]; then
  ngrok http "$PORT" --url "$NGROK_URL"
else
  ngrok http "$PORT"
fi
