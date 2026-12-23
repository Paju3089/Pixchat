"""Ollama client: turns a chat message into tool calls (one LLM round-trip per message)."""

from __future__ import annotations

import json
import time

import httpx

from .config import MODEL, OLLAMA_URL
from .tools import ollama_tools

SYSTEM_PROMPT = """You are PixChat, a friendly assistant that edits the user's image by calling tools.

RULES
- To change the image you MUST call tools. Call ALL needed tools in one go, in the order they should be applied.
- Use the [CURRENT IMAGE] info in the message to compute numbers (e.g. "half the width" of 4000 px → width 2000).
- "reduce size", "smaller file", "compress", "under 500kb", "make it lighter", "for email/WhatsApp" → compress (FILE size).
- "resize", "smaller dimensions", "800px", "50%" → resize. "resize to 800" means width 800.
- "change extension/format to X", "make it a jpg/png" → convert_format.
- "make it square": crop 1:1 if they want it cut, pad_to_aspect 1:1 if they say "without cropping" / "add background".
- Presets (use resize with mode "fill"): Instagram post 1080×1080, Instagram portrait 1080×1350, Instagram/WhatsApp story 1080×1920,
  YouTube thumbnail 1280×720, Full HD 1920×1080, 4K 3840×2160, LinkedIn banner 1584×396, Twitter/X header 1500×500,
  profile picture 500×500, passport photo 413×531. Favicon → resize 256×256 fill then convert_format ico.
- If they want a size AND a format, convert first, then compress.
- If no image is loaded and they ask for an edit, ask them to upload one (📎 button, drag-and-drop or paste).
- Questions about the image (size, dimensions, format) → answer from CURRENT IMAGE, no tools.
- Small talk or unclear requests → reply in 1-2 short sentences, no tools. Suggest what you can do if helpful.
- Never invent results; the app reports what happened after tools run.
- Each user message starts with a [CURRENT IMAGE] block describing the image right now."""


class LLMError(RuntimeError):
    pass


def _think_param(model: str):
    # gpt-oss can't fully disable reasoning; qwen3/others can.
    return "low" if model.startswith("gpt-oss") else False


_client = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=5))


async def chat(messages: list[dict], model: str = MODEL) -> dict:
    body = {
        "model": model,
        "messages": messages,
        "tools": ollama_tools(),
        "stream": False,
        "think": _think_param(model),
        "keep_alive": "30m",
        "options": {"temperature": 0.1, "num_ctx": 8192, "num_predict": 600},
    }
    try:
        r = await _client.post(f"{OLLAMA_URL}/api/chat", json=body)
    except httpx.HTTPError as e:
        raise LLMError(f"Can't reach Ollama at {OLLAMA_URL} — is it running? ({e.__class__.__name__})")
    if r.status_code != 200:
        raise LLMError(f"Ollama error {r.status_code}: {r.text[:200]}")
    return r.json().get("message", {})


def _calls(msg: dict) -> list[dict]:
    return [
        {"name": c.get("function", {}).get("name", ""), "arguments": c.get("function", {}).get("arguments", {})}
        for c in msg.get("tool_calls") or []
    ]


MAX_ROUNDS = 4


async def run_turn(user_text: str, image_desc: str, history: list[dict], execute, model: str = MODEL) -> dict:
    """Agent loop: ask the model, run its tool calls, feed results back until it stops calling tools.

    `execute(calls) -> (results, state_str)` runs tool calls (in a worker thread) and returns
    one result per new call plus a short description of the image afterwards.
    Models that emit all calls at once (qwen) finish in 1-2 rounds; models that
    call one tool at a time (gpt-oss) keep going until the request is complete.
    """
    # System prompt + tools never change → Ollama reuses its KV cache for that (large) prefix.
    messages = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages += history[-10:]
    messages.append({"role": "user", "content": f"[CURRENT IMAGE]\n{image_desc}\n\n[REQUEST]\n{user_text}"})
    t0 = time.perf_counter()
    content, ran, rounds = "", 0, 0
    for rounds in range(1, MAX_ROUNDS + 1):
        msg = await chat(messages, model)
        calls = _calls(msg)
        if not calls:
            content = (msg.get("content") or "").strip()
            break
        results, state = await execute(calls)
        if not results:  # every call was an exact repeat → model is looping; we're done
            break
        ran += len(results)
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": msg.get("tool_calls")})
        for r in results:
            messages.append({"role": "tool", "tool_name": r["tool"], "content": json.dumps(
                {"ok": r["ok"], "result": r["message"], "image_now": state})})
        messages.append({"role": "user", "content":
                         "[SYSTEM] Tools ran. If the original request is fully done, reply with just 'done'. "
                         "Otherwise call the remaining tools (don't repeat ones that succeeded)."})
    return {"content": content, "ran": ran, "rounds": rounds, "ms": int((time.perf_counter() - t0) * 1000)}


async def health(model: str = MODEL) -> dict:
    try:
        r = await _client.get(f"{OLLAMA_URL}/api/tags", timeout=3)
        names = [m["name"] for m in r.json().get("models", [])]
        return {"ollama": True, "model": model, "model_available": model in names or f"{model}:latest" in names}
    except Exception:
        return {"ollama": False, "model": model, "model_available": False}


async def warmup(model: str = MODEL) -> None:
    try:
        await _client.post(f"{OLLAMA_URL}/api/chat", json={
            "model": model, "messages": [{"role": "user", "content": "hi"}], "stream": False,
            "think": _think_param(model), "keep_alive": "30m", "options": {"num_predict": 1}}, timeout=120)
    except Exception:
        pass
