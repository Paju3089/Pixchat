"""Chats ("sessions"): version history (for undo), transcript, files on disk.

Everything a chat needs is persisted under DATA_DIR/<chat id>/ (session.json + image files),
so chat history survives server restarts. Chats are deleted SESSION_TTL_SECONDS after
their last activity. Decoded pixels are cached in memory only while a chat is in use.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from . import imaging
from .config import DATA_DIR, MAX_VERSIONS, SESSION_TTL_SECONDS

log = logging.getLogger("pixchat")

PIXEL_CACHE_IDLE_SECONDS = 15 * 60  # drop decoded pixels of chats idle this long
EMPTY_CHAT_TTL_SECONDS = 3600  # chats that never got a message


@dataclass
class Work:
    """Mutable editing state: lossless pixels + how they'll be encoded.

    Edits always apply to decoded pixels, so chaining edits never stacks JPEG
    re-compression artifacts. Format/quality/target size are encoding settings
    that get re-applied after every pixel change.
    """

    pixels: Image.Image
    fmt: str
    quality: int | None = None
    target_kb: float | None = None
    exif: bytes | None = None
    encoded: imaging.Encoded | None = None  # cache; cleared when pixels/settings change

    def touch(self) -> None:
        self.encoded = None


@dataclass
class Version:
    n: int
    path: Path
    preview_path: Path
    fmt: str
    width: int
    height: int
    size: int
    label: str
    quality: int | None = None
    target_kb: float | None = None
    has_exif: bool = False
    notes: list[str] = field(default_factory=list)
    _pixels: Image.Image | None = field(default=None, repr=False)
    _exif: bytes | None = field(default=None, repr=False)

    @property
    def pixels(self) -> Image.Image:
        if self._pixels is None:  # lazy reload after restart / cache eviction
            img, _, exif = imaging.open_image(self.path.read_bytes())
            self._pixels, self._exif = img, (exif if self.has_exif else None)
        return self._pixels

    def work(self) -> Work:
        px = self.pixels
        return Work(pixels=px, fmt=self.fmt, quality=self.quality, target_kb=self.target_kb, exif=self._exif)

    def evict(self) -> None:
        self._pixels = self._exif = None

    def to_json(self) -> dict:
        return {"n": self.n, "file": self.path.name, "preview": self.preview_path.name, "fmt": self.fmt,
                "width": self.width, "height": self.height, "size": self.size, "label": self.label,
                "quality": self.quality, "target_kb": self.target_kb, "has_exif": self.has_exif, "notes": self.notes}

    @classmethod
    def from_json(cls, d: dict, base: Path) -> "Version":
        return cls(n=d["n"], path=base / d["file"], preview_path=base / d["preview"], fmt=d["fmt"],
                   width=d["width"], height=d["height"], size=d["size"], label=d["label"], quality=d.get("quality"),
                   target_kb=d.get("target_kb"), has_exif=d.get("has_exif", False), notes=d.get("notes", []))


class Session:
    def __init__(self, sid: str, owner: str):
        self.id = sid
        self.owner = owner
        self.dir = DATA_DIR / sid
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.turn_lock = asyncio.Lock()  # one chat turn at a time per chat
        self.created = self.last_active = time.time()
        self.title = ""
        self.original_name = "image"
        # Every version ever made in this chat (transcript cards link to them),
        # plus the undo stack of version numbers for the image currently being edited.
        self.versions: dict[int, Version] = {}
        self.stack: list[int] = []
        self.pos = -1
        self.llm_history: list[dict] = []
        self.display: list[dict] = []  # transcript for the UI
        self._counter = 0

    # ------------------------------------------------------------ versions
    @property
    def current(self) -> Version | None:
        return self.versions[self.stack[self.pos]] if self.pos >= 0 else None

    @property
    def original(self) -> Version | None:
        return self.versions[self.stack[0]] if self.stack else None

    def load_upload(self, data: bytes, filename: str) -> Version:
        img, fmt, exif = imaging.open_image(data)
        stem = re.sub(r"[^\w\-. ]", "", Path(filename or "image").stem).strip() or "image"
        self.original_name = stem[:60]
        if not self.title:
            self.title = Path(filename or "image").name[:80]
        src_ext = Path(filename or "").suffix.lower().lstrip(".") or imaging.FORMATS[fmt][1]
        if not re.fullmatch(r"[a-z0-9]{1,5}", src_ext):
            src_ext = imaging.FORMATS[fmt][1]
        self.stack, self.pos = [], -1  # new image → fresh undo history
        work = Work(pixels=img, fmt=fmt, exif=exif)
        return self._commit(work, "original upload", raw=(data, src_ext))  # uploaded bytes kept untouched

    def start_work(self) -> Work:
        cur = self.current
        assert cur is not None
        return cur.work()

    def commit(self, work: Work, label: str) -> Version:
        return self._commit(work, label)

    def _commit(self, work: Work, label: str, raw: tuple[bytes, str] | None = None) -> Version:
        self._counter += 1
        n = self._counter
        if raw:
            data, ext = raw
            enc = imaging.Encoded(data, work.fmt, None, *work.pixels.size)
        else:
            enc = work.encoded or _encode(work)
            ext = imaging.FORMATS[enc.fmt][1]
            data = enc.data
        path = self.dir / f"v{n}.{ext}"
        path.write_bytes(data)
        prev = self.dir / f"v{n}_preview.webp"
        prev.write_bytes(imaging.make_preview(work.pixels))
        v = Version(n, path, prev, work.fmt, enc.width, enc.height, len(data), label, enc.quality,
                    work.target_kb, bool(work.exif), enc.notes, _pixels=work.pixels, _exif=work.exif)
        self.versions[n] = v
        self.stack = self.stack[: self.pos + 1] + [n]  # a new edit after undo drops the redo branch
        if len(self.stack) > MAX_VERSIONS:  # cap undo depth (files stay: the transcript shows them)
            self.stack = [self.stack[0]] + self.stack[-(MAX_VERSIONS - 1):]
        self.pos = len(self.stack) - 1
        self._trim_cache()
        return v

    def _trim_cache(self) -> None:
        """Keep decoded pixels only for the original + the last few undo steps."""
        keep = set(self.stack[-3:]) | {self.stack[0]} if self.stack else set()
        for n, v in self.versions.items():
            if n not in keep:
                v.evict()

    def evict_all(self) -> None:
        for v in self.versions.values():
            v.evict()

    def undo(self, steps: int = 1) -> Version:
        if self.pos <= 0:
            raise imaging.ImageOpError("Nothing to undo — this is the original.")
        self.pos = max(0, self.pos - max(1, steps))
        return self.versions[self.stack[self.pos]]

    def reset(self) -> Version:
        if not self.stack:
            raise imaging.ImageOpError("No image loaded.")
        self.pos = 0
        return self.versions[self.stack[0]]

    def version(self, n: int) -> Version | None:
        return self.versions.get(n)

    def download_name(self, v: Version) -> str:
        suffix = "" if v.label == "original upload" else "_edited"
        return f"{self.original_name}{suffix}.{v.path.suffix.lstrip('.')}"

    def describe(self) -> str:
        v = self.current
        if not v:
            return "No image is loaded yet."
        lines = [
            f"File: {self.original_name}",
            f"Dimensions: {v.width}×{v.height} px (aspect {_ratio(v.width, v.height)})",
            f"Format: {v.fmt.upper()}",
            f"File size: {human_size(v.size)}",
            f"Quality: {v.quality if v.quality else 'original/not set'}",
            f"Transparency: {'yes' if imaging.has_transparency(v.pixels) else 'no'}",
            f"Metadata (EXIF): {'yes' if v.has_exif else 'none'}",
            f"Edits so far: {', '.join(self.versions[n].label for n in self.stack[1:self.pos + 1]) or 'none'}",
        ]
        return "\n".join(lines)

    def info(self, v: Version | None = None) -> dict | None:
        v = v or self.current
        if not v:
            return None
        orig = self.original or v
        return {
            "version": v.n,
            "width": v.width,
            "height": v.height,
            "format": v.fmt,
            "size": v.size,
            "size_human": human_size(v.size),
            "quality": v.quality,
            "label": v.label,
            "notes": [x for x in v.notes if not x.startswith("quality")],
            "url": f"/api/image/{self.id}/{v.n}",
            "preview": f"/api/image/{self.id}/{v.n}/preview",
            "download_name": self.download_name(v),
            "can_undo": self.pos > 0,
            "original_size": orig.size,
            "original_version": orig.n,
            "metadata": v.has_exif,
        }

    def summary(self) -> dict:
        cur = self.current
        return {
            "id": self.id,
            "title": self.title or "New chat",
            "created": self.created,
            "updated": self.last_active,
            "expires": self.last_active + SESSION_TTL_SECONDS,
            "thumb": f"/api/image/{self.id}/{cur.n}/preview" if cur else None,
            "subtitle": f"{cur.width}×{cur.height} · {cur.fmt.upper()} · {human_size(cur.size)}" if cur else "",
        }

    def remember(self, role: str, content: str) -> None:
        self.llm_history.append({"role": role, "content": content})
        self.llm_history[:] = self.llm_history[-12:]

    def set_title_from(self, text: str) -> None:
        if not self.title and text:
            self.title = text.strip().replace("\n", " ")[:80]

    # ------------------------------------------------------------ persistence
    def save(self) -> None:
        data = {
            "id": self.id, "owner": self.owner, "title": self.title, "created": self.created,
            "last_active": self.last_active, "original_name": self.original_name, "counter": self._counter,
            "stack": self.stack, "pos": self.pos, "versions": [v.to_json() for v in self.versions.values()],
            "llm_history": self.llm_history, "display": self.display,
        }
        tmp = self.dir / "session.json.tmp"
        tmp.write_text(json.dumps(data, ensure_ascii=False))
        os.replace(tmp, self.dir / "session.json")

    @classmethod
    def load(cls, d: Path) -> "Session":
        data = json.loads((d / "session.json").read_text())
        s = cls(data["id"], data["owner"])
        s.title = data.get("title", "")
        s.created = data["created"]
        s.last_active = data["last_active"]
        s.original_name = data.get("original_name", "image")
        s._counter = data.get("counter", 0)
        s.versions = {v["n"]: Version.from_json(v, s.dir) for v in data.get("versions", [])}
        s.stack = [n for n in data.get("stack", []) if n in s.versions]
        s.pos = min(data.get("pos", -1), len(s.stack) - 1)
        s.llm_history = data.get("llm_history", [])
        s.display = data.get("display", [])
        return s

    def destroy(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


def _sync_pixels(work: Work, enc: imaging.Encoded) -> None:
    """If hitting a size target forced a downscale, make the pixels match what was saved."""
    if (enc.width, enc.height) != work.pixels.size:
        work.pixels = work.pixels.resize((enc.width, enc.height), Image.Resampling.LANCZOS)


def _encode(work: Work) -> imaging.Encoded:
    if work.target_kb:
        enc = imaging.compress_to(work.pixels, work.fmt, work.target_kb, None, work.exif)
        _sync_pixels(work, enc)
        return enc
    q = work.quality if work.fmt in imaging.LOSSY else None
    data = imaging.encode(work.pixels, work.fmt, q, work.exif)
    return imaging.Encoded(data, work.fmt, q or (imaging.DEFAULT_QUALITY if work.fmt in imaging.LOSSY else None),
                           *work.pixels.size)


def ensure_encoded(work: Work) -> imaging.Encoded:
    if work.encoded is None:
        work.encoded = _encode(work)
    return work.encoded


def _ratio(w: int, h: int) -> str:
    from math import gcd

    g = gcd(w, h)
    a, b = w // g, h // g
    return f"{a}:{b}" if a <= 50 and b <= 50 else f"{w / h:.2f}:1"


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.2f} MB"


# ---------------------------------------------------------------- store

_ID = re.compile(r"[\w\-]{8,40}")


class SessionStore:
    def __init__(self):
        self._s: dict[str, Session] = {}
        self._lock = threading.Lock()
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._load_all()

    def _load_all(self) -> None:
        for d in DATA_DIR.iterdir():
            if not d.is_dir():
                continue
            try:
                s = Session.load(d)
            except Exception:
                shutil.rmtree(d, ignore_errors=True)  # unreadable / pre-history leftovers
                continue
            self._s[s.id] = s
        removed = self.sweep()
        log.info("loaded %d chats (%d expired)", len(self._s), removed)

    def create(self, owner: str) -> Session:
        sid = secrets.token_urlsafe(12)
        with self._lock:
            s = self._s[sid] = Session(sid, owner)
        return s

    def get(self, sid: str | None, owner: str | None) -> Session | None:
        if not sid or not _ID.fullmatch(sid):
            return None
        s = self._s.get(sid)
        if not s or s.owner != owner:
            return None
        s.last_active = time.time()
        return s

    def list_for(self, owner: str) -> list[dict]:
        chats = [s for s in self._s.values() if s.owner == owner and s.display]
        chats.sort(key=lambda s: s.last_active, reverse=True)
        return [s.summary() for s in chats]

    def delete(self, sid: str) -> bool:
        with self._lock:
            s = self._s.pop(sid, None)
        if s:
            s.destroy()
        return s is not None

    def sweep(self) -> int:
        """Delete expired chats; free decoded pixels of idle ones."""
        now = time.time()
        with self._lock:
            dead = [k for k, s in self._s.items()
                    if s.last_active < now - SESSION_TTL_SECONDS
                    or (not s.display and s.last_active < now - EMPTY_CHAT_TTL_SECONDS)]
            for k in dead:
                self._s.pop(k).destroy()
            for s in self._s.values():
                if s.last_active < now - PIXEL_CACHE_IDLE_SECONDS:
                    s.evict_all()
        if dead:
            log.info("auto-deleted %d expired chats", len(dead))
        return len(dead)
