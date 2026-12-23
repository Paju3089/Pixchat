import io
from PIL import Image
from app.session import Session
from app import tools
import app.config as c

def make_png():
    img = Image.radial_gradient("L").resize((2000, 1500)).convert("RGB")
    b = io.BytesIO(); img.save(b, "PNG"); return b.getvalue()

def run(s, *calls):
    r = tools.run_calls(s, [{"name": n, "arguments": a} for n, a in calls])["results"]
    for x in r: print("  ", x["ok"], x["tool"], "-", x["message"])
    i = s.info(); print("   =>", i["width"], i["height"], i["format"], i["size_human"], "q", i["quality"])
    return r

s = Session("testsession01", "test")
s.load_upload(make_png(), "photo.png")
print(s.describe())
run(s, ("resize", {"width": 800}), ("convert_format", {"format": "webp"}), ("compress", {"target_kb": 20}))
run(s, ("rotate", {"degrees": 90}))          # target size should persist
run(s, ("undo", {}))
run(s, ("crop", {"aspect_ratio": "1:1"}), ("apply_filter", {"name": "grayscale"}))
run(s, ("resize", {"width": "1080", "height": 1080, "mode": "fill"}), ("convert_format", {"format": "jpg"}))
run(s, ("compress", {"target_kb": 1}))       # impossible-ish -> downscale
run(s, ("pad_to_aspect", {"aspect_ratio": "16:9", "color": "black"}))
run(s, ("convert_format", {"format": "ico"}))
run(s, ("reset_to_original", {}), ("compress", {}))  # PNG compress -> palette
run(s, ("resize_image", {"percent": 25}), ("bogus", {}))
s.destroy()
