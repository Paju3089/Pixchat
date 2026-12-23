"""Image operations. Pure Pillow — the LLM never touches pixels, it only picks these functions."""

from __future__ import annotations

import io
from dataclasses import dataclass, field

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:  # pragma: no cover - optional
    pass

Image.MAX_IMAGE_PIXELS = 120_000_000  # ~120 MP guard against decompression bombs

# Formats we can write. key = user-facing name, value = Pillow format name + extension.
FORMATS = {
    "jpeg": ("JPEG", "jpg"),
    "png": ("PNG", "png"),
    "webp": ("WEBP", "webp"),
    "avif": ("AVIF", "avif"),
    "gif": ("GIF", "gif"),
    "bmp": ("BMP", "bmp"),
    "tiff": ("TIFF", "tiff"),
    "ico": ("ICO", "ico"),
}
LOSSY = {"jpeg", "webp", "avif"}
ALPHA_OK = {"png", "webp", "avif", "gif", "tiff", "ico"}
DEFAULT_QUALITY = 90

PIL_TO_KEY = {v[0]: k for k, v in FORMATS.items()}
PIL_TO_KEY.update({"MPO": "jpeg", "HEIF": "jpeg", "HEIC": "jpeg"})  # HEIC input gets saved as JPEG by default


class ImageOpError(ValueError):
    """User-facing error (bad parameters, impossible request)."""


@dataclass
class Encoded:
    data: bytes
    fmt: str  # key into FORMATS
    quality: int | None
    width: int
    height: int
    notes: list[str] = field(default_factory=list)


def normalize_format(name: str) -> str:
    n = name.lower().strip().lstrip(".")
    n = {"jpg": "jpeg", "tif": "tiff", "heic": "jpeg", "heif": "jpeg"}.get(n, n)
    if n not in FORMATS:
        raise ImageOpError(f"Unsupported format '{name}'. Supported: {', '.join(FORMATS)}.")
    return n


def open_image(data: bytes) -> tuple[Image.Image, str, bytes | None]:
    """Open + validate upload. Returns (image, format_key, exif_bytes)."""
    try:
        img = Image.open(io.BytesIO(data))
        src_format = img.format or "PNG"
        img.load()
    except Image.DecompressionBombError:
        raise ImageOpError("That image is too large (over 120 megapixels).")
    except Exception:
        raise ImageOpError("That file doesn't look like an image I can read.")
    exif = img.info.get("exif")
    img = ImageOps.exif_transpose(img)  # bake in phone rotation
    if exif:
        try:
            ex = Image.Exif()
            ex.load(exif)
            ex[0x0112] = 1  # orientation already applied
            exif = ex.tobytes()
        except Exception:
            exif = None
    if img.mode not in ("RGB", "RGBA", "L", "LA"):
        img = img.convert("RGBA" if _has_alpha(img) else "RGB")
    return img, PIL_TO_KEY.get(src_format, "png"), exif


def _has_alpha(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA"):
        return True
    return img.mode == "P" and "transparency" in img.info


def has_transparency(img: Image.Image) -> bool:
    if not _has_alpha(img):
        return False
    alpha = img.getchannel("A") if img.mode in ("RGBA", "LA") else img.convert("RGBA").getchannel("A")
    return alpha.getextrema()[0] < 255


def _flatten(img: Image.Image, bg=(255, 255, 255)) -> Image.Image:
    if not _has_alpha(img):
        return img.convert("RGB") if img.mode not in ("RGB", "L") else img
    rgba = img.convert("RGBA")
    base = Image.new("RGB", rgba.size, bg)
    base.paste(rgba, mask=rgba.getchannel("A"))
    return base


def encode(img: Image.Image, fmt: str, quality: int | None = None, exif: bytes | None = None,
           png_colors: int | None = None) -> bytes:
    pil_fmt, _ = FORMATS[fmt]
    q = quality or DEFAULT_QUALITY
    out = io.BytesIO()
    kw: dict = {}
    if exif and fmt in ("jpeg", "webp", "png", "avif", "tiff"):
        kw["exif"] = exif

    if fmt == "jpeg":
        im = _flatten(img)
        im.save(out, pil_fmt, quality=q, optimize=True, progressive=True, subsampling=0 if q >= 90 else 2, **kw)
    elif fmt == "png":
        im = img
        if png_colors:
            im = img.convert("RGBA").quantize(colors=png_colors, method=Image.Quantize.FASTOCTREE, dither=Image.Dither.FLOYDSTEINBERG)
        im.save(out, pil_fmt, optimize=True, **kw)
    elif fmt == "webp":
        img.save(out, pil_fmt, quality=q, method=4, **kw)
    elif fmt == "avif":
        img.save(out, pil_fmt, quality=q, speed=7, **kw)
    elif fmt == "gif":
        im = img.convert("RGBA").quantize(colors=256) if _has_alpha(img) else img.convert("RGB").quantize(colors=256)
        im.save(out, pil_fmt, optimize=True)
    elif fmt == "bmp":
        _flatten(img).save(out, pil_fmt)
    elif fmt == "tiff":
        img.save(out, pil_fmt, compression="tiff_lzw", **kw)
    elif fmt == "ico":
        im = img.convert("RGBA")
        side = min(256, max(im.size))
        im = ImageOps.contain(im, (side, side))
        sizes = [s for s in (16, 32, 48, 64, 128, 256) if s <= side] or [side]
        im.save(out, pil_fmt, sizes=[(s, s) for s in sizes])
    return out.getvalue()


# ---------------------------------------------------------------- operations

def resize(img: Image.Image, width: int | None = None, height: int | None = None,
           percent: float | None = None, mode: str = "fit") -> tuple[Image.Image, str]:
    w, h = img.size
    if percent:
        if not 1 <= percent <= 1000:
            raise ImageOpError("Percent must be between 1 and 1000.")
        nw, nh = max(1, round(w * percent / 100)), max(1, round(h * percent / 100))
        return img.resize((nw, nh), Image.Resampling.LANCZOS), f"resized to {percent:g}% ({nw}×{nh})"
    if not width and not height:
        raise ImageOpError("Tell me a width, a height, or a percentage to resize to.")
    for v in (width, height):
        if v is not None and not 1 <= v <= 16000:
            raise ImageOpError("Dimensions must be between 1 and 16000 px.")
    if width and not height:
        nw, nh = width, max(1, round(h * width / w))
    elif height and not width:
        nw, nh = max(1, round(w * height / h)), height
    else:
        assert width and height
        if mode == "stretch":
            nw, nh = width, height
        elif mode == "fill":
            out = ImageOps.fit(img, (width, height), Image.Resampling.LANCZOS)
            return out, f"resized and cropped to fill {width}×{height}"
        else:  # fit inside box, keep aspect
            r = min(width / w, height / h)
            nw, nh = max(1, round(w * r)), max(1, round(h * r))
    return img.resize((nw, nh), Image.Resampling.LANCZOS), f"resized to {nw}×{nh}"


def crop(img: Image.Image, aspect_ratio: str | None = None, anchor: str = "center",
         left: int | None = None, top: int | None = None, width: int | None = None,
         height: int | None = None) -> tuple[Image.Image, str]:
    W, H = img.size
    if aspect_ratio:
        try:
            a, b = (float(x) for x in aspect_ratio.replace("/", ":").replace("x", ":").split(":"))
            target = a / b
        except Exception:
            raise ImageOpError(f"Couldn't understand aspect ratio '{aspect_ratio}'. Use something like 16:9.")
        if W / H > target:
            cw, ch = round(H * target), H
        else:
            cw, ch = W, round(W / target)
        x = {"left": 0, "right": W - cw}.get(anchor, (W - cw) // 2)
        y = {"top": 0, "bottom": H - ch}.get(anchor, (H - ch) // 2)
        return img.crop((x, y, x + cw, y + ch)), f"cropped to {aspect_ratio} ({cw}×{ch})"
    if width and height:
        x = left if left is not None else (W - width) // 2
        y = top if top is not None else (H - height) // 2
        x, y = max(0, x), max(0, y)
        box = (x, y, min(W, x + width), min(H, y + height))
        if box[2] <= box[0] or box[3] <= box[1]:
            raise ImageOpError("That crop box is outside the image.")
        return img.crop(box), f"cropped to {box[2]-box[0]}×{box[3]-box[1]}"
    raise ImageOpError("Tell me an aspect ratio (like 1:1) or a crop width and height.")


def pad(img: Image.Image, aspect_ratio: str = "1:1", color: str = "white") -> tuple[Image.Image, str]:
    W, H = img.size
    try:
        a, b = (float(x) for x in aspect_ratio.replace("/", ":").split(":"))
    except Exception:
        raise ImageOpError(f"Couldn't understand aspect ratio '{aspect_ratio}'.")
    target = a / b
    if W / H > target:
        nw, nh = W, round(W / target)
    else:
        nw, nh = round(H * target), H
    if color == "transparent":
        canvas = Image.new("RGBA", (nw, nh), (0, 0, 0, 0))
        src = img.convert("RGBA")
    else:
        try:
            canvas = Image.new("RGB", (nw, nh), color)
        except ValueError:
            raise ImageOpError(f"Unknown color '{color}'.")
        src = _flatten(img)
    canvas.paste(src, ((nw - W) // 2, (nh - H) // 2), src if src.mode == "RGBA" else None)
    return canvas, f"padded to {aspect_ratio} ({nw}×{nh}) with {color}"


def rotate(img: Image.Image, degrees: float) -> tuple[Image.Image, str]:
    d = degrees % 360
    if d == 0:
        return img, "no rotation needed"
    # Positive = clockwise (how people talk); Pillow rotates counter-clockwise.
    exact = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_90}
    if d in exact:
        out = img.transpose(exact[d])
    else:
        fill = (0, 0, 0, 0) if _has_alpha(img) else "white"
        out = img.rotate(-d, resample=Image.Resampling.BICUBIC, expand=True, fillcolor=fill)
    return out, f"rotated {degrees:g}° clockwise"


def flip(img: Image.Image, direction: str) -> tuple[Image.Image, str]:
    if direction == "vertical":
        return img.transpose(Image.Transpose.FLIP_TOP_BOTTOM), "flipped vertically"
    return img.transpose(Image.Transpose.FLIP_LEFT_RIGHT), "flipped horizontally (mirrored)"


def adjust(img: Image.Image, brightness: float | None = None, contrast: float | None = None,
           saturation: float | None = None, sharpness: float | None = None) -> tuple[Image.Image, str]:
    alpha = img.getchannel("A") if img.mode == "RGBA" else None
    base = img.convert("RGB") if img.mode not in ("RGB", "L") else img
    done = []
    for name, val, cls in (("brightness", brightness, ImageEnhance.Brightness),
                           ("contrast", contrast, ImageEnhance.Contrast),
                           ("saturation", saturation, ImageEnhance.Color),
                           ("sharpness", sharpness, ImageEnhance.Sharpness)):
        if val is None or val == 1:
            continue
        if not 0 <= val <= 5:
            raise ImageOpError(f"{name} factor must be between 0 and 5 (1 = unchanged).")
        base = cls(base).enhance(val)
        done.append(f"{name} {'+' if val > 1 else '−'}{abs(round((val - 1) * 100))}%")
    if not done:
        raise ImageOpError("Nothing to adjust — say e.g. 'brighter' or 'more contrast'.")
    if alpha is not None:
        base = base.convert("RGBA")
        base.putalpha(alpha)
    return base, "adjusted " + ", ".join(done)


def apply_filter(img: Image.Image, name: str, strength: float | None = None) -> tuple[Image.Image, str]:
    alpha = img.getchannel("A") if img.mode in ("RGBA", "LA") else None
    rgb = img.convert("RGB")
    if name == "grayscale":
        out = ImageOps.grayscale(rgb)
        if alpha is not None:
            out = out.convert("LA")
            out.putalpha(alpha)
        return out, "converted to black & white"
    if name == "sepia":
        g = ImageOps.grayscale(rgb)
        out = ImageOps.colorize(g, "#2b1d0e", "#f5e6c8", mid="#a0784a")
    elif name == "invert":
        out = ImageOps.invert(rgb)
    elif name == "blur":
        out = rgb.filter(ImageFilter.GaussianBlur(strength or 4))
    elif name == "sharpen":
        out = rgb.filter(ImageFilter.UnsharpMask(radius=2, percent=int((strength or 1) * 120), threshold=3))
    elif name == "auto_enhance":
        out = ImageOps.autocontrast(rgb, cutoff=1)
        out = ImageEnhance.Color(out).enhance(1.1)
    else:
        raise ImageOpError(f"Unknown filter '{name}'.")
    if alpha is not None:
        out = out.convert("RGBA")
        out.putalpha(alpha)
    return out, {"sepia": "applied sepia", "invert": "inverted colors", "blur": "blurred",
                 "sharpen": "sharpened", "auto_enhance": "auto-enhanced"}[name]


def compress_to(img: Image.Image, fmt: str, target_kb: float | None, quality: int | None,
                exif: bytes | None, allow_downscale: bool = True) -> Encoded:
    """Encode to hit a target file size (binary search on quality, then downscale if needed)."""
    if quality is not None and target_kb is None:
        if fmt not in LOSSY:
            raise ImageOpError(f"{fmt.upper()} has no quality setting. Convert to JPEG/WebP or give a target size.")
        q = max(1, min(100, quality))
        d = encode(img, fmt, q, exif)
        return Encoded(d, fmt, q, *img.size, [f"saved at quality {q}"])

    if target_kb is None:
        raise ImageOpError("Give me a target size (e.g. 200 KB) or a quality (1-100).")
    target = target_kb * 1024
    notes: list[str] = []
    cur = img
    for _ in range(12):  # downscale loop
        if fmt in LOSSY:
            lo, hi, best = 15, 95, None
            while lo <= hi:
                mid = (lo + hi) // 2
                d = encode(cur, fmt, mid, exif)
                if len(d) <= target:
                    best, lo = (d, mid), mid + 1
                else:
                    hi = mid - 1
            if best:
                return Encoded(best[0], fmt, best[1], *cur.size, notes + [f"quality {best[1]}"])
        elif fmt == "png":
            for colors in (None, 256, 128, 64):
                d = encode(cur, fmt, exif=exif, png_colors=colors)
                if len(d) <= target:
                    if colors:
                        notes.append(f"reduced to {colors} colors")
                    return Encoded(d, fmt, None, *cur.size, notes)
        else:
            d = encode(cur, fmt, exif=exif)
            if len(d) <= target:
                return Encoded(d, fmt, None, *cur.size, notes)
        if not allow_downscale:
            break
        nw, nh = int(cur.width * 0.85), int(cur.height * 0.85)
        if nw < 16 or nh < 16:
            break
        cur = img.resize((nw, nh), Image.Resampling.LANCZOS)
        notes = [f"had to shrink dimensions to {nw}×{nh}"]
    raise ImageOpError(
        f"Couldn't get this {fmt.upper()} under {target_kb:g} KB"
        + ("" if allow_downscale else " without shrinking it")
        + ". Try WebP/JPEG or a bigger target."
    )


def make_preview(img: Image.Image, max_side: int = 1280) -> bytes:
    im = img.copy()
    im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    if _has_alpha(im):
        im.convert("RGBA").save(out, "WEBP", quality=82, method=3)
    else:
        im.convert("RGB").save(out, "WEBP", quality=82, method=3)
    return out.getvalue()
