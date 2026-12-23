from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import imaging, llm, tools
from .config import MAX_UPLOAD_MB, PIN, ROOT, SESSION_TTL_SECONDS
from .session import Session, SessionStore

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
log = logging.getLogger("pixchat")
store = SessionStore()
STATIC = ROOT / "static"
CLIENT_COOKIE = "pixchat_client"


@asynccontextmanager
async def lifespan(app: FastAPI):
    asyncio.create_task(llm.warmup())

    async def sweeper():
        while True:
            await asyncio.sleep(600)
            await run_in_threadpool(store.sweep)

    task = asyncio.create_task(sweeper())
    yield
    task.cancel()


app = FastAPI(title="PixChat", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ------------------------------------------------------------------ identity + optional PIN

# The cookie holds a token derived from the PIN, never the PIN itself.
PIN_COOKIE = "pixchat_auth"
PIN_TOKEN = hmac.new(PIN.encode(), b"pixchat-auth-v1", hashlib.sha256).hexdigest() if PIN else ""

# Brute-force guard: per-address lockout plus a global cap (stops guessing spread over many addresses).
FAIL_WINDOW = 15 * 60          # seconds
FAILS_PER_IP = 5               # wrong PINs per address per window
FAILS_GLOBAL = 50              # wrong PINs from everyone per window
_fails: dict[str, deque] = defaultdict(deque)
_fails_all: deque = deque()


def _client_ip(request: Request) -> str:
    """Real visitor address. Behind ngrok the TCP peer is 127.0.0.1 and ngrok appends the visitor's
    address as the LAST X-Forwarded-For entry (earlier entries can be forged by the visitor)."""
    peer = request.client.host if request.client else ""
    if peer in ("127.0.0.1", "::1"):
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[-1].strip()
    return peer


def _recent(q: deque, now: float) -> int:
    while q and q[0] < now - FAIL_WINDOW:
        q.popleft()
    return len(q)


@app.middleware("http")
async def gate(request: Request, call_next):
    path = request.url.path
    if PIN and path.startswith("/api/") and path not in ("/api/login", "/api/health"):
        if not hmac.compare_digest(request.cookies.get(PIN_COOKIE, ""), PIN_TOKEN):
            return JSONResponse({"detail": "pin_required"}, status_code=401)
    # Each browser gets an anonymous id; chat history is private to it.
    cid = request.cookies.get(CLIENT_COOKIE, "")
    new = not (16 <= len(cid) <= 40 and cid.replace("-", "").replace("_", "").isalnum())
    if new:
        cid = secrets.token_urlsafe(18)
    request.state.client = cid
    resp = await call_next(request)
    if new:
        resp.set_cookie(CLIENT_COOKIE, cid, httponly=True, samesite="lax", max_age=400 * 86400)
    return resp


class LoginBody(BaseModel):
    pin: str


@app.post("/api/login")
async def login(request: Request, body: LoginBody):
    if not PIN:
        return {"ok": True}
    ip, now = _client_ip(request), time.time()
    if len(_fails) > 500:  # forget addresses whose failures have expired
        for k in [k for k, q in _fails.items() if not _recent(q, now)]:
            del _fails[k]
    if _recent(_fails[ip], now) >= FAILS_PER_IP or _recent(_fails_all, now) >= FAILS_GLOBAL:
        raise HTTPException(429, "Too many wrong attempts. Try again in 15 minutes.")
    if not hmac.compare_digest(body.pin.encode(), PIN.encode()):
        _fails[ip].append(now)
        _fails_all.append(now)
        log.warning("wrong PIN from %s", ip)
        await asyncio.sleep(1)
        raise HTTPException(401, "Wrong PIN")
    _fails.pop(ip, None)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(PIN_COOKIE, PIN_TOKEN, httponly=True, samesite="strict", max_age=30 * 86400,
                    secure=request.headers.get("x-forwarded-proto") == "https")
    return resp


# ------------------------------------------------------------------ pages / health

@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
async def health():
    h = await llm.health()
    h["pin_required"] = bool(PIN)
    h["retention_hours"] = SESSION_TTL_SECONDS / 3600
    return h


# ------------------------------------------------------------------ chats

def _session(request: Request, sid: str) -> Session:
    s = store.get(sid, request.state.client)
    if not s:
        raise HTTPException(404, "session_expired")
    return s


def _save(s: Session) -> None:
    with s.lock:
        s.save()


@app.get("/api/chats")
async def list_chats(request: Request):
    return {"chats": store.list_for(request.state.client), "retention_hours": SESSION_TTL_SECONDS / 3600}


@app.post("/api/session")
async def new_session(request: Request):
    return {"id": store.create(request.state.client).id}


@app.get("/api/session/{sid}")
async def get_session(request: Request, sid: str):
    s = _session(request, sid)
    return {"id": s.id, "title": s.title, "messages": s.display, "image": s.info()}


@app.delete("/api/session/{sid}")
async def delete_session(request: Request, sid: str):
    s = _session(request, sid)
    async with s.turn_lock:
        store.delete(s.id)
    return {"ok": True}


# ------------------------------------------------------------------ chat

async def _read_upload(file: UploadFile) -> bytes:
    limit = MAX_UPLOAD_MB * 1024 * 1024
    buf = bytearray()
    while chunk := await file.read(1024 * 1024):
        buf += chunk
        if len(buf) > limit:
            raise imaging.ImageOpError(f"That file is over {MAX_UPLOAD_MB} MB.")
    return bytes(buf)


def _compose(results: list[dict]) -> str:
    ok = [r for r in results if r["ok"]]
    bad = [r for r in results if not r["ok"]]
    parts = []
    if ok:
        text = "Done — " + "; ".join(r["message"] for r in ok) + "."
        parts.append(text[0].upper() + text[1:])
    for r in bad:
        parts.append(f"⚠️ Couldn't {r['tool'].replace('_', ' ')}: {r['message']}")
    return "\n".join(parts) or "Nothing changed."


def _respond(s: Session, *entries: dict) -> dict:
    s.display.extend(entries)
    _save(s)
    return {"messages": list(entries), "image": s.info(), "chat": s.summary()}


@app.post("/api/chat")
async def chat(request: Request, session_id: str = Form(...), message: str = Form(""),
               file: UploadFile | None = File(None)):
    s = _session(request, session_id)
    message = message.strip()[:2000]
    user_entry: dict = {"role": "user", "text": message}
    bot: dict = {"role": "bot", "text": ""}

    async with s.turn_lock:
        if file is not None and file.filename:
            try:
                data = await _read_upload(file)

                def load():
                    with s.lock:
                        return s.load_upload(data, file.filename or "image")
                v = await run_in_threadpool(load)
            except imaging.ImageOpError as e:
                s.set_title_from(file.filename)
                bot["text"] = f"⚠️ {e}"
                return _respond(s, user_entry | {"text": message or f"📎 {file.filename}"}, bot)
            user_entry["image"] = s.info(v)
            s.remember("user", f"[uploaded {file.filename}]")
            if not message:
                info = s.info(v)
                bot["text"] = (f"Got **{file.filename}** — {v.width}×{v.height}, {v.fmt.upper()}, {info['size_human']}.\n"
                               "What would you like to do? e.g. *resize to 1080px wide*, *convert to WebP*, *make it under 200 KB*.")
                s.remember("assistant", bot["text"])
                return _respond(s, user_entry, bot)

        if not message:
            raise HTTPException(400, "Empty message")
        s.set_title_from(message)

        batch = tools.Batch(s)

        async def execute(calls):
            def work():
                with s.lock:
                    return batch.apply(calls), batch.state()
            return await run_in_threadpool(work)

        before = s.current.n if s.current else None
        try:
            p = await llm.run_turn(message, s.describe(), s.llm_history, execute)
        except llm.LLMError as e:
            p = {"error": str(e)}

        def finish():
            with s.lock:
                return batch.finish()
        results = await run_in_threadpool(finish)

        if "error" in p and not results:
            bot["text"] = f"⚠️ {p['error']}"
            return _respond(s, user_entry, bot)

        bot["ms"] = p.get("ms")
        s.remember("user", message)
        if results:
            bot["text"] = _compose(results)
            bot["ops"] = results
            if (s.current.n if s.current else None) != before:
                bot["image"] = s.info()
            s.remember("assistant", "Tools run: " + "; ".join(
                f"{r['tool']} → {'ok: ' if r['ok'] else 'failed: '}{r['message']}" for r in results))
        else:
            bot["text"] = p.get("content") or "Sorry, I didn't catch that. Try *resize to 50%* or *convert to PNG*."
            s.remember("assistant", bot["text"])
        return _respond(s, user_entry, bot)


class ToolBody(BaseModel):
    session_id: str
    name: str
    arguments: dict = {}
    label: str = ""


@app.post("/api/tool")
async def direct_tool(request: Request, body: ToolBody):
    """Quick-action buttons call tools directly — instant, no LLM round-trip."""
    s = _session(request, body.session_id)
    if not tools.resolve(body.name):
        raise HTTPException(400, "Unknown tool")
    label = body.label or body.name
    async with s.turn_lock:
        before = s.current.n if s.current else None

        def work():
            with s.lock:
                return tools.run_calls(s, [{"name": body.name, "arguments": body.arguments}])["results"]
        results = await run_in_threadpool(work)
        bot = {"role": "bot", "text": _compose(results), "ops": results}
        if (s.current.n if s.current else None) != before:
            bot["image"] = s.info()
        s.remember("user", label)
        s.remember("assistant", bot["text"])
        return _respond(s, {"role": "user", "text": label, "quick": True}, bot)


# ------------------------------------------------------------------ files

MEDIA = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp", "avif": "image/avif", "gif": "image/gif",
         "bmp": "image/bmp", "tiff": "image/tiff", "ico": "image/x-icon"}


@app.get("/api/image/{sid}/{n}")
async def image_file(request: Request, sid: str, n: int, download: int = 0):
    s = _session(request, sid)
    v = s.version(n)
    if not v or not v.path.exists():
        raise HTTPException(404, "Version no longer available")
    media = MEDIA.get(v.fmt, "application/octet-stream")
    if v.path.suffix.lower() in (".heic", ".heif"):
        media = "image/heic"
    return FileResponse(v.path, media_type=media, filename=s.download_name(v) if download else None,
                        content_disposition_type="attachment" if download else "inline")


@app.get("/api/image/{sid}/{n}/preview")
async def image_preview(request: Request, sid: str, n: int):
    s = _session(request, sid)
    v = s.version(n)
    if not v or not v.preview_path.exists():
        raise HTTPException(404, "Version no longer available")
    return FileResponse(v.preview_path, media_type="image/webp", headers={"Cache-Control": "private, max-age=86400"})
