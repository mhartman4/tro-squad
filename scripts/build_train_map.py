"""Build client/public/train-map.jpg from WMATA's vector rail map PDF.

Renders the PDF at high resolution, cropped to the map area, then applies the
"v0" dark-mode look: each pixel's lightness is flipped while hue and
saturation are kept, so the white background goes dark and black text goes
light, while strongly coloured pixels (the rail lines) keep their real colours.
Black is then lifted to the app's background colour (#21292f).

Usage:
    pip install pymupdf pillow numpy
    python scripts/build_train_map.py design/train-map/system-map-rail.pdf client/public/train-map.jpg
"""
import math
import sys

import numpy as np
import pymupdf
from PIL import Image

# Map area of the PDF page, in PDF points (matches the original crop).
CROP_PT = (8.0, 266.6, 8.0 + 1055.07, 266.6 + 899.18)
# Output width in pixels: 2x the original 1868px image. Higher looks a little
# sharper zoomed in but costs phones a lot of memory to decode.
OUT_WIDTH = 3736
JPEG_QUALITY = 82
APP_BG = (0x21, 0x29, 0x2F)


def _matrix_and_clip():
    clip = pymupdf.Rect(*CROP_PT)
    scale = OUT_WIDTH / clip.width
    return pymupdf.Matrix(scale, scale), clip


def render(page):
    matrix, clip = _matrix_and_clip()
    pix = page.get_pixmap(matrix=matrix, clip=clip, colorspace=pymupdf.csRGB, alpha=False)
    return np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, 3)


def _is_marker_circle(d):
    """A black or white circle from a station marker (dot or transfer bullseye)."""
    r = d["rect"]
    if not all(item[0] == "c" for item in d["items"]):
        return False  # circles are drawn purely from Bezier curves
    if abs(r.width - r.height) > 0.6 or not 11 <= r.width <= 40:
        return False  # skips tiny icons and anything not round
    # A square bounding box isn't enough: the VRE logo is a tilted ellipse.
    # On a true circle every curve endpoint is the same distance from the
    # centre. Rings are two circles in one shape (and the hole is not always
    # exactly centred), so check each circle about its own centre.
    subpaths, current = [], []
    for item in d["items"]:
        if current and abs(item[1] - current[-1][4]) > 0.01:
            subpaths.append(current)
            current = []
        current.append(item)
    subpaths.append(current)
    for sub in subpaths:
        pts = [item[1] for item in sub]
        c = pymupdf.Point(sum(p.x for p in pts) / len(pts), sum(p.y for p in pts) / len(pts))
        dists = [abs(p - c) for p in pts]
        if min(dists) < 0.97 * max(dists):
            return False
    fill = d.get("fill")
    if d["type"] != "f" or fill is None:
        return False
    lo, hi = min(fill[:3]), max(fill[:3])
    return lo > 0.95 or hi < 0.25  # white disc or near-black ring, not line badges


def render_markers(page):
    """Re-draw just the station markers, in their original colours, as an RGBA
    layer (premultiplied alpha) at the same scale and crop as render()."""
    doc = pymupdf.open()
    layer = doc.new_page(width=page.rect.width, height=page.rect.height)
    for d in page.get_drawings():  # drawing order is kept, so bullseyes stack right
        if not _is_marker_circle(d):
            continue
        shape = layer.new_shape()
        for _, p1, p2, p3, p4 in d["items"]:
            shape.draw_bezier(p1, p2, p3, p4)
        shape.finish(fill=d["fill"], color=None, even_odd=d.get("even_odd", False), closePath=True)
        shape.commit()
    matrix, clip = _matrix_and_clip()
    pix = layer.get_pixmap(matrix=matrix, clip=clip, colorspace=pymupdf.csRGB, alpha=True)
    return np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, 4)


# Labels that sit on top of busy line art (U St is drawn over the Yellow line's
# hatching, Archives over the Yellow line) get a dark halo so the light text
# stays readable.
HALO_LABELS = {
    "U St", "African-Amer Civil", "War Mem’l/Cardozo",
    "Archives", "Navy Mem’l-Penn Quarter", "L’Enfant Plaza",
    "Metro Center", "Federal Triangle", "Smithsonian", "National Mall",
}
HALO_PT = 1.8  # halo thickness in PDF points


def render_halo_labels(page, text_rgb):
    """Re-draw HALO_LABELS in text_rgb with a halo in the app background colour,
    as an RGBA layer (premultiplied) at the same scale and crop as render().
    Uses the PDF's own embedded fonts and exact character positions."""
    from scipy import ndimage

    doc = pymupdf.open()
    layer = doc.new_page(width=page.rect.width, height=page.rect.height)
    fonts = {}
    for i, (xref, _, _, basefont, _, _, _) in enumerate(page.get_fonts(full=True)):
        _, _, _, buf = page.parent.extract_font(xref)
        layer.insert_font(fontname=f"F{i}", fontbuffer=buf)
        fonts[basefont.split("+")[-1]] = f"F{i}"
    found = set()
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                text = "".join(c["c"] for c in span["chars"])
                if text not in HALO_LABELS:
                    continue
                found.add(text)
                # Some labels are set at an angle; turn each letter to match.
                dx, dy = line["dir"]
                angle = math.degrees(math.atan2(-dy, dx))
                for ch in span["chars"]:
                    if ch["c"].strip():
                        origin = pymupdf.Point(ch["origin"])
                        layer.insert_text(origin, ch["c"], fontname=fonts[span["font"]],
                                          fontsize=span["size"], color=(0, 0, 0),
                                          morph=(origin, pymupdf.Matrix(angle)) if angle else None)
    missing = HALO_LABELS - found
    if missing:
        raise SystemExit(f"halo labels not found in the PDF: {sorted(missing)}")

    matrix, clip = _matrix_and_clip()
    pix = layer.get_pixmap(matrix=matrix, clip=clip, alpha=True)
    glyph = np.frombuffer(pix.samples, np.uint8).reshape(pix.h, pix.w, pix.n)[..., -1].astype(np.float32) / 255.0

    # Halo: the glyph coverage grown by HALO_PT, with a softened edge.
    r = max(1, round(HALO_PT * matrix.a))
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
    halo = ndimage.grey_dilation(glyph, footprint=(xx * xx + yy * yy) <= r * r)
    halo = ndimage.uniform_filter(halo, size=3)

    bg = np.array(APP_BG, dtype=np.float32)
    fg = np.array(text_rgb, dtype=np.float32)
    # Text over halo, both premultiplied.
    rgb = fg * glyph[..., None] + bg * (halo * (1 - glyph))[..., None]
    alpha = np.maximum(glyph, halo)
    return np.dstack([rgb, alpha * 255]).clip(0, 255).astype(np.uint8)


def composite(base, layer):
    """Lay the premultiplied RGBA marker layer over the darkened map."""
    a = layer[..., 3:4].astype(np.float32) / 255.0
    out = base.astype(np.float32) * (1 - a) + layer[..., :3].astype(np.float32)
    return np.clip(out, 0, 255).round().astype(np.uint8)


def darken(img):
    rgb = img.astype(np.float32) / 255.0
    mx, mn = rgb.max(axis=2, keepdims=True), rgb.min(axis=2, keepdims=True)
    chroma = mx - mn
    # HLS lightness flip with hue and saturation kept: chroma is unchanged, so
    # every channel shifts by (1 - 2L) = 1 - (max + min).
    flipped = np.clip(rgb + (1.0 - (mx + mn)), 0, 1)
    # Keep saturated line colours, flip everything pale or grey.
    t = np.clip((chroma - 0.38) / (0.6 - 0.38), 0, 1)
    t = t * t * (3 - 2 * t)  # smoothstep
    out = flipped * (1 - t) + rgb * t
    bg = np.array(APP_BG, dtype=np.float32) / 255.0
    out = bg + out * (1 - bg)
    return (np.clip(out, 0, 1) * 255).round().astype(np.uint8)


if __name__ == "__main__":
    src, dst = sys.argv[1], sys.argv[2]
    page = pymupdf.open(src)[0]
    # Darken the whole map, then put the station markers back on top exactly as
    # WMATA draws them (black ring, white centre) instead of inverted.
    img = composite(darken(render(page)), render_markers(page))
    # Labels are black (#231f20) in the PDF; use the same colour the darken
    # step turns them into, so haloed labels match the rest.
    text_rgb = darken(np.array([[[0x23, 0x1F, 0x20]]], dtype=np.uint8))[0, 0]
    img = Image.fromarray(composite(img, render_halo_labels(page, text_rgb)))
    img.save(dst, quality=JPEG_QUALITY, optimize=True, progressive=True)
    print(f"wrote {dst} ({img.width}x{img.height})")
