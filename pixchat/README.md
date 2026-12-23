# PixChat

Chat-based image editor served on your local network. Upload an image, then ask for changes in plain words:
*"Instagram post as WebP under 150 KB"*, *"rotate left"*, *"remove location data"*, *"undo"*.

A local LLM (via Ollama) only **decides** which edits to make. The edits themselves run in Pillow,
so results are exact and fast, and no image ever leaves this Mac.

## Run

```bash
./run.sh                                   # default model: qwen3-vl:4b-instruct, port 8000
PIXCHAT_MODEL=gpt-oss:latest ./run.sh      # bigger model, slower
PIXCHAT_PIN=4821 ./run.sh                  # ask for a PIN before anyone can use it
PORT=9000 ./run.sh
```

It prints the address to share, e.g. `http://192.168.1.5:8000`. Anyone on the same Wi-Fi can open it.

### Away from home (ngrok)

```bash
ngrok config add-authtoken <token>                 # once, token from dashboard.ngrok.com
PIXCHAT_PIN='sunny-mango-42' ./run-ngrok.sh        # prints a public https:// link
```

The server listens on `127.0.0.1` only, so other devices on the same Wi-Fi can't reach it; only ngrok can.
A PIN of at least 8 characters is required. After 5 wrong PINs an address is locked out for 15 minutes,
and after 50 wrong PINs from everyone combined, all logins are paused for 15 minutes.
ngrok decrypts traffic on its servers, so images pass through ngrok before reaching this Mac.

**First time someone on another device connects:** macOS may ask *"Allow incoming network connections?"*
for Python. Click **Allow**. If you missed it: System Settings → Network → Firewall → Options → allow Python.

## How it works

```
browser ──► FastAPI (app/main.py)
              │  message + [CURRENT IMAGE] description
              ▼
           Ollama (localhost only) ── returns tool calls ──┐
              ▲                                            │
              └── tool results (agent loop, ≤4 rounds) ◄── Pillow ops (app/imaging.py)
```

- `app/tools.py`: the 12 tools the LLM can call (resize, convert_format, compress, crop, pad_to_aspect,
  rotate, flip, adjust, apply_filter, strip_metadata, undo, reset_to_original). Every argument is validated.
- `app/session.py`: per-browser session holding lossless pixels in memory. Edits never re-compress an
  already compressed JPEG. A size target ("under 200 KB") stays in effect for later edits.
  Each chat message counts as one undo step.
- `app/llm.py`: system prompt + agent loop. The prompt prefix never changes, so Ollama can reuse its KV cache.
- Quick-action buttons call tools directly with no LLM round trip, so they're instant.
- **Chat history** (left sidebar): every chat is saved to `data/<chat id>/` (`session.json` + image files),
  so history survives server restarts. Each browser gets an anonymous cookie, and only sees its own chats.
- **Auto-delete:** a chat and all its images are deleted **2 days after it was last used**. The check runs
  every 10 minutes and at startup. Chats that never received a message are removed after 1 hour.
  Chats can also be deleted right away from the sidebar (trash icon).
- Memory: decoded images are cached only for chats in use and unloaded after 15 idle minutes.

## Models (tested on M4 / 24 GB)

| Model | Score | Avg time per message | Notes |
|---|---|---|---|
| `qwen3-vl:4b-instruct` | 17/17 | ~1.7 s | **default**; ~4.5 GB RAM; can see images (future features) |
| `gpt-oss:latest` (20B) | 17/17 | ~3.4 s | larger model; uses ~12 GB RAM |
| `qwen3-vl:4b` (thinking) | — | ~60 s | always thinks before answering, so it's unusable here |

Compare models yourself: `uv run python -m tests.eval_llm <model>`

## Settings (env vars)

| Var | Default | |
|---|---|---|
| `PIXCHAT_MODEL` | `qwen3-vl:4b-instruct` | any Ollama model with tool support |
| `PIXCHAT_PIN` | *(none)* | shared PIN for LAN access |
| `PIXCHAT_MAX_UPLOAD_MB` | 40 | |
| `PIXCHAT_MAX_VERSIONS` | 12 | undo depth |
| `PIXCHAT_SESSION_TTL` | 172800 (2 days) | seconds after last use before a chat is auto-deleted |
| `OLLAMA_URL` | `http://127.0.0.1:11434` | keep Ollama on localhost; don't expose it to the network |
