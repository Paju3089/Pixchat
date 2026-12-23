#!/usr/bin/env bash
# Start PixChat on your local network.
#   ./run.sh                      → default model, port 8000
#   PIXCHAT_MODEL=gpt-oss:latest ./run.sh
#   PIXCHAT_PIN=1234 ./run.sh     → require a PIN
#   PORT=9000 ./run.sh
set -euo pipefail
cd "$(dirname "$0")"
PORT="${PORT:-8000}"
IP="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo 'your-ip')"
HOST="$(scutil --get LocalHostName 2>/dev/null || hostname -s)"
echo ""
echo "  PixChat  ·  model: ${PIXCHAT_MODEL:-qwen3-vl:4b-instruct}"
echo "  This Mac:     http://localhost:${PORT}"
echo "  Your network: http://${IP}:${PORT}   (or http://${HOST}.local:${PORT})"
[ -n "${PIXCHAT_PIN:-}" ] && echo "  PIN required: yes"
echo ""
# caffeinate -i keeps the Mac from idle-sleeping while the server is up.
exec caffeinate -i uv run uvicorn app.main:app --host 0.0.0.0 --port "$PORT" --log-level warning
