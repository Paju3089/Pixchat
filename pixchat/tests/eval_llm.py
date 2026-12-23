"""End-to-end check: request → model → tools → resulting image.

Usage: uv run python -m tests.eval_llm [model]
"""
import asyncio
import io
import sys

from PIL import Image

from app import llm, tools
from app.session import Session

sys.stdout.reconfigure(line_buffering=True)


def photo() -> bytes:
    img = Image.effect_mandelbrot((4032, 3024), (-2.2, -1.2, 1.0, 1.2), 60).convert("RGB")
    ex = Image.Exif()
    ex[0x010F] = "Apple"
    b = io.BytesIO()
    img.save(b, "JPEG", quality=92, exif=ex.tobytes())
    return b.getvalue()


PHOTO = photo()


def names(r):
    return [x["tool"] for x in r if x["ok"]]


CASES = [
    ("resize to 800px", lambda r, i: i["width"] == 800),
    ("convert this to png", lambda r, i: i["format"] == "png"),
    ("reduce the size to under 500kb", lambda r, i: i["size"] <= 500 * 1024),
    ("make it half the size and save as webp", lambda r, i: i["width"] == 2016 and i["format"] == "webp"),
    ("i need it for instagram post", lambda r, i: (i["width"], i["height"]) == (1080, 1080)),
    ("change extension to jpg and make it under 1mb", lambda r, i: i["format"] == "jpeg" and i["size"] <= 1024 * 1024),
    ("rotate left", lambda r, i: (i["width"], i["height"]) == (3024, 4032)),
    ("make it black and white", lambda r, i: "apply_filter" in names(r)),
    ("remove location data", lambda r, i: not i["metadata"]),
    ("make it square but don't cut anything", lambda r, i: i["width"] == i["height"] == 4032),
    ("a bit brighter please", lambda r, i: "adjust" in names(r)),
    ("what's the resolution of this image?", lambda r, i: not r),
    ("hi! what can you do?", lambda r, i: not r),
    ("make the width 1200 and height 600, crop if needed", lambda r, i: (i["width"], i["height"]) == (1200, 600)),
    ("compress it", lambda r, i: i["size"] < len(PHOTO)),
    ("youtube thumbnail as jpg under 300kb", lambda r, i: (i["width"], i["height"]) == (1280, 720) and i["size"] <= 300 * 1024),
    ("undo that", lambda r, i: i["width"] == 4032, "setup"),
]


async def main(model):
    await llm.warmup(model)
    passed = total = 0
    for case in CASES:
        text, check = case[0], case[1]
        s = Session("evalsession" + str(abs(hash(text)) % 10**6), "test")
        s.load_upload(PHOTO, "IMG_4021.jpg")
        if len(case) > 2:
            tools.run_calls(s, [{"name": "resize", "arguments": {"width": 1000}}])
            s.remember("user", "resize to 1000 wide")
            s.remember("assistant", "Tools run: resize → ok: resized to 1000×750")
        batch = tools.Batch(s)

        async def execute(calls):
            return batch.apply(calls), batch.state()

        try:
            p = await llm.run_turn(text, s.describe(), s.llm_history, execute, model=model)
        except llm.LLMError as e:
            print("LLM error", e)
            continue
        results = batch.finish()
        info = s.info()
        ok = bool(check(results, info))
        passed += ok
        total += p["ms"]
        did = "; ".join(f'{x["tool"]}{x.get("args", "")}{"" if x["ok"] else " ✗ " + x["message"]}' for x in results) \
            or f'TEXT: {p["content"][:60]!r}'
        print(f'{"✅" if ok else "❌"} {p["ms"]:>5}ms r{p["rounds"]}  {text:<48} → {did}  ⇒ {info["width"]}×{info["height"]} {info["format"]} {info["size_human"]}')
        s.destroy()
    print(f"\n{model}: {passed}/{len(CASES)} passed, avg {total // len(CASES)} ms/turn")


asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "qwen3-vl:4b-instruct"))
