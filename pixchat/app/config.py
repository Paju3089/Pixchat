import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("PIXCHAT_DATA", ROOT / "data"))

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.getenv("PIXCHAT_MODEL", "qwen3-vl:4b-instruct")

MAX_UPLOAD_MB = int(os.getenv("PIXCHAT_MAX_UPLOAD_MB", "40"))
MAX_VERSIONS = int(os.getenv("PIXCHAT_MAX_VERSIONS", "12"))  # undo depth per session
SESSION_TTL_SECONDS = int(os.getenv("PIXCHAT_SESSION_TTL", str(2 * 24 * 3600)))  # chats auto-delete 2 days after last use
PIN = os.getenv("PIXCHAT_PIN", "")  # optional shared PIN for LAN access
