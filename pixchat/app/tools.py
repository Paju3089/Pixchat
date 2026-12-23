"""Tool registry: schemas the LLM sees + validated execution against a session."""

from __future__ import annotations

import json
import types
import typing
from typing import Any, Callable, Literal, Optional

from pydantic import BaseModel, Field, ValidationError, field_validator

from . import imaging
from .session import Session, Work, _sync_pixels, ensure_encoded, human_size


# ------------------------------------------------------------------ argument models

class ResizeArgs(BaseModel):
    width: Optional[int] = Field(None, description="Target width in pixels. If only width is given, height keeps the aspect ratio.")
    height: Optional[int] = Field(None, description="Target height in pixels. If only height is given, width keeps the aspect ratio.")
    percent: Optional[float] = Field(None, description="Scale by percentage instead of pixels, e.g. 50 = half size.")
    mode: Literal["fit", "fill", "stretch"] = Field(
        "fit", description="Only when BOTH width and height are given. fit = fit inside the box keeping aspect; "
                           "fill = exactly that size, cropping the excess (use for presets like 1080x1080); stretch = distort.")


class ConvertArgs(BaseModel):
    format: Literal["jpeg", "png", "webp", "avif", "gif", "bmp", "tiff", "ico"] = Field(
        ..., description="Output file format. jpg = jpeg. ico = favicon/icon.")

    @field_validator("format", mode="before")
    @classmethod
    def _norm(cls, v):
        v = str(v).lower().strip().lstrip(".")
        return {"jpg": "jpeg", "tif": "tiff", "favicon": "ico", "icon": "ico"}.get(v, v)


class CompressArgs(BaseModel):
    target_kb: Optional[float] = Field(None, description="Maximum file size in KB (1 MB = 1024 KB). Use this when the user names a size.")
    quality: Optional[int] = Field(None, description="Quality 1-100 for JPEG/WebP/AVIF when no size is named. 'a bit' = 80, default 75, 'a lot' = 55.")
    allow_downscale: bool = Field(True, description="Allow shrinking dimensions if the target size can't be reached otherwise.")


class CropArgs(BaseModel):
    aspect_ratio: Optional[str] = Field(None, description="Crop to an aspect ratio like '1:1', '16:9', '4:5', '9:16'.")
    anchor: Literal["center", "top", "bottom", "left", "right"] = Field("center", description="Which part to keep when cropping to a ratio.")
    left: Optional[int] = Field(None, description="Crop box left edge in px (box mode).")
    top: Optional[int] = Field(None, description="Crop box top edge in px (box mode).")
    width: Optional[int] = Field(None, description="Crop box width in px (box mode).")
    height: Optional[int] = Field(None, description="Crop box height in px (box mode).")


class PadArgs(BaseModel):
    aspect_ratio: str = Field("1:1", description="Target aspect ratio, e.g. '1:1' to make square without cropping.")
    color: str = Field("white", description="Background color name or hex (e.g. 'white', 'black', '#ff0000'), or 'transparent'.")


class RotateArgs(BaseModel):
    degrees: float = Field(..., description="Degrees clockwise. Use negative for counter-clockwise / 'left'. 'Right' = 90.")


class FlipArgs(BaseModel):
    direction: Literal["horizontal", "vertical"] = Field("horizontal", description="horizontal = mirror left-right; vertical = upside down.")


class AdjustArgs(BaseModel):
    brightness: Optional[float] = Field(None, description="Multiplier, 1 = unchanged. 'brighter' = 1.2, 'much brighter' = 1.5, 'darker' = 0.8.")
    contrast: Optional[float] = Field(None, description="Multiplier, 1 = unchanged. 'more contrast' = 1.25.")
    saturation: Optional[float] = Field(None, description="Multiplier, 1 = unchanged. 'more vivid' = 1.3, 'muted' = 0.7.")
    sharpness: Optional[float] = Field(None, description="Multiplier, 1 = unchanged. 'sharper' = 1.5.")


class FilterArgs(BaseModel):
    name: Literal["grayscale", "sepia", "blur", "sharpen", "invert", "auto_enhance"] = Field(
        ..., description="grayscale = black & white. auto_enhance = automatic contrast/color fix.")
    strength: Optional[float] = Field(None, description="Only for blur (radius px, default 4) or sharpen (default 1).")


class StripArgs(BaseModel):
    pass


class UndoArgs(BaseModel):
    steps: int = Field(1, description="How many edits to undo.")


class ResetArgs(BaseModel):
    pass


# ------------------------------------------------------------------ handlers (pixel / settings edits on Work)

def _resize(w: Work, a: ResizeArgs) -> str:
    w.pixels, msg = imaging.resize(w.pixels, a.width, a.height, a.percent, a.mode)
    return msg


def _convert(w: Work, a: ConvertArgs) -> str:
    fmt = imaging.normalize_format(a.format)
    note = ""
    if fmt not in imaging.ALPHA_OK and imaging.has_transparency(w.pixels):
        note = " (transparent areas filled with white)"
    if w.fmt == fmt:
        return f"already {fmt.upper()}"
    if fmt == "ico" and max(w.pixels.size) > 256:
        from PIL import ImageOps
        w.pixels = ImageOps.contain(w.pixels, (256, 256))
        note += f" (scaled to {w.pixels.width}×{w.pixels.height}, the ICO maximum)"
    w.fmt = fmt
    if fmt not in imaging.LOSSY:
        w.quality = None
        w.target_kb = None if fmt != "png" else w.target_kb
    return f"converted to {fmt.upper()}{note}"


def _compress(w: Work, a: CompressArgs) -> str:
    if a.target_kb is None and a.quality is None:
        a.quality = 75
    if a.target_kb is None and w.fmt not in imaging.LOSSY:
        if w.fmt == "png":
            # PNG is lossless — "compress" means palette reduction.
            target = max(1.0, len(imaging.encode(w.pixels, "png")) / 1024 * 0.5)
            a.target_kb = target
        else:
            raise imaging.ImageOpError(f"{w.fmt.upper()} can't be compressed by quality. Convert it to JPEG or WebP first.")
    w.target_kb = a.target_kb
    w.quality = None if a.target_kb else a.quality
    w.touch()
    enc = imaging.compress_to(w.pixels, w.fmt, a.target_kb, w.quality, w.exif, a.allow_downscale)
    _sync_pixels(w, enc)
    w.encoded = enc
    extra = f" ({', '.join(enc.notes)})" if enc.notes else ""
    return f"compressed to {human_size(len(enc.data))}{extra}"


def _crop(w: Work, a: CropArgs) -> str:
    w.pixels, msg = imaging.crop(w.pixels, a.aspect_ratio, a.anchor, a.left, a.top, a.width, a.height)
    return msg


def _pad(w: Work, a: PadArgs) -> str:
    w.pixels, msg = imaging.pad(w.pixels, a.aspect_ratio, a.color)
    return msg


def _rotate(w: Work, a: RotateArgs) -> str:
    w.pixels, msg = imaging.rotate(w.pixels, a.degrees)
    return msg


def _flip(w: Work, a: FlipArgs) -> str:
    w.pixels, msg = imaging.flip(w.pixels, a.direction)
    return msg


def _adjust(w: Work, a: AdjustArgs) -> str:
    w.pixels, msg = imaging.adjust(w.pixels, a.brightness, a.contrast, a.saturation, a.sharpness)
    return msg


def _filter(w: Work, a: FilterArgs) -> str:
    w.pixels, msg = imaging.apply_filter(w.pixels, a.name, a.strength)
    return msg


def _strip(w: Work, a: StripArgs) -> str:
    if not w.exif:
        return "no metadata to remove"
    w.exif = None
    return "removed metadata (EXIF, GPS location)"


ToolFn = Callable[[Work, Any], str]

TOOLS: dict[str, tuple[type[BaseModel], ToolFn | None, str]] = {
    "resize": (ResizeArgs, _resize, "Change image dimensions (pixels or percent). Also for presets like 'Instagram post' (1080x1080 fill)."),
    "convert_format": (ConvertArgs, _convert, "Change the file format/extension (jpg, png, webp, avif, gif, bmp, tiff, ico)."),
    "compress": (CompressArgs, _compress, "Reduce FILE size (KB/MB) — to a target size or a quality level. Use for 'reduce size', 'make it lighter', 'under 200kb'."),
    "crop": (CropArgs, _crop, "Cut the image to an aspect ratio (e.g. square 1:1) or to a pixel box."),
    "pad_to_aspect": (PadArgs, _pad, "Add borders/background to reach an aspect ratio WITHOUT cutting anything off (e.g. 'make square with white background')."),
    "rotate": (RotateArgs, _rotate, "Rotate the image."),
    "flip": (FlipArgs, _flip, "Mirror the image horizontally or flip vertically."),
    "adjust": (AdjustArgs, _adjust, "Change brightness, contrast, saturation or sharpness."),
    "apply_filter": (FilterArgs, _filter, "Apply a filter: grayscale (black & white), sepia, blur, sharpen, invert, auto_enhance."),
    "strip_metadata": (StripArgs, _strip, "Remove EXIF metadata such as GPS location and camera info, for privacy."),
    "undo": (UndoArgs, None, "Undo the last edit(s)."),
    "reset_to_original": (ResetArgs, None, "Go back to the originally uploaded image."),
}

ALIASES = {
    "resize_image": "resize", "scale": "resize", "change_format": "convert_format", "convert": "convert_format",
    "change_extension": "convert_format", "reduce_size": "compress", "compress_image": "compress",
    "crop_image": "crop", "rotate_image": "rotate", "mirror": "flip", "grayscale": "apply_filter",
    "filter": "apply_filter", "remove_metadata": "strip_metadata", "reset": "reset_to_original",
    "pad": "pad_to_aspect",
}


# ------------------------------------------------------------------ schema for Ollama

def _json_type(tp: Any) -> dict:
    origin = typing.get_origin(tp)
    if origin in (typing.Union, types.UnionType):
        args = [t for t in typing.get_args(tp) if t is not type(None)]
        return _json_type(args[0])
    if origin is Literal:
        vals = list(typing.get_args(tp))
        return {"type": "string", "enum": vals}
    return {"type": {int: "integer", float: "number", bool: "boolean", str: "string"}.get(tp, "string")}


def ollama_tools() -> list[dict]:
    """Flat, simple JSON schemas (no anyOf) — small models handle these much better."""
    out = []
    for name, (model, _, desc) in TOOLS.items():
        props, required = {}, []
        for fname, f in model.model_fields.items():
            p = _json_type(f.annotation)
            if f.description:
                p["description"] = f.description
            props[fname] = p
            if f.is_required():
                required.append(fname)
        out.append({"type": "function", "function": {
            "name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": required}}})
    return out


# ------------------------------------------------------------------ execution

_ZERO_MEANS_UNSET = {"percent", "width", "height", "target_kb", "quality", "strength"}


def _clean_args(raw: Any) -> dict:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            raw = {}
    if not isinstance(raw, dict):
        return {}
    # Small models love sending ""/null/0 for optional fields they don't mean to use.
    out = {}
    for k, v in raw.items():
        if v in (None, "", "null", "None", "none"):
            continue
        if k in _ZERO_MEANS_UNSET and v in (0, "0", 0.0):
            continue
        out[k] = v
    return out


def resolve(name: str) -> str | None:
    n = (name or "").strip()
    if n in TOOLS:
        return n
    return ALIASES.get(n.lower())


class Batch:
    """Accumulates edits across one chat turn (possibly several LLM rounds) → ONE undo step."""

    def __init__(self, session: Session):
        self.s = session
        self.work: Work | None = None
        self.labels: list[str] = []
        self.seen: set[str] = set()
        self.results: list[dict] = []

    def state(self) -> str:
        if self.work is not None:
            w = self.work
            size = f", {human_size(len(w.encoded.data))}" if w.encoded else ""
            return f"{w.pixels.width}×{w.pixels.height} {w.fmt.upper()}{size}"
        v = self.s.current
        return f"{v.width}×{v.height} {v.fmt.upper()}, {human_size(v.size)}" if v else "no image"

    def _flush(self) -> None:
        if self.work is not None and self.labels:
            ensure_encoded(self.work)
            self.s.commit(self.work, "; ".join(self.labels))
        self.work, self.labels = None, []

    def apply(self, calls: list[dict]) -> list[dict]:
        """Run calls in order. Returns one result per NEW call (exact repeats are skipped)."""
        out: list[dict] = []
        for call in calls:
            r = self._one(call)
            if r is not None:
                out.append(r)
        self.results += out
        return out

    def _one(self, call: dict) -> dict | None:
        raw_name = call.get("name", "")
        name = resolve(raw_name)
        raw_args = _clean_args(call.get("arguments"))
        if not name:
            return {"tool": raw_name or "?", "ok": False, "message": f"unknown tool '{raw_name}'"}
        key = name + json.dumps(raw_args, sort_keys=True)
        if key in self.seen:  # models occasionally repeat a call verbatim
            return None
        self.seen.add(key)
        model, fn, _ = TOOLS[name]
        try:
            args = model.model_validate(raw_args)
        except ValidationError as e:
            err = "; ".join(f"{'.'.join(map(str, x['loc'])) or 'args'}: {x['msg']}" for x in e.errors())
            return {"tool": name, "ok": False, "message": f"invalid parameters ({err})"}
        if self.s.current is None:
            return {"tool": name, "ok": False, "message": "no image uploaded yet"}
        try:
            if fn is None:  # undo / reset operate on history
                self._flush()
                v = self.s.undo(args.steps) if name == "undo" else self.s.reset()
                msg = "undid last edit" if name == "undo" else "reverted to original"
                return {"tool": name, "ok": True, "message": f"{msg} → {v.width}×{v.height} {v.fmt.upper()}"}
            if self.work is None:
                self.work = self.s.start_work()
            w = self.work
            before = (id(w.pixels), w.fmt, w.exif)
            msg = fn(w, args)
            if name != "compress" and (id(w.pixels), w.fmt, w.exif) != before:
                w.touch()  # pixels/format changed → re-encode at commit
            self.labels.append(msg)
            return {"tool": name, "args": args.model_dump(exclude_none=True, exclude_defaults=True), "ok": True, "message": msg}
        except imaging.ImageOpError as e:
            return {"tool": name, "ok": False, "message": str(e)}

    def finish(self) -> list[dict]:
        try:
            self._flush()
        except imaging.ImageOpError as e:
            self.results.append({"tool": "save", "ok": False, "message": str(e)})
        return self.results


def run_calls(session: Session, calls: list[dict]) -> dict:
    b = Batch(session)
    b.apply(calls)
    return {"results": b.finish()}
