#!/usr/bin/env python3
"""
Mindforge - Automated stickman Shorts renderer
==============================================
Renders a daily 5-scene video package (JSON from generate.py) into a vertical
1080x1920 H.264 MP4 (~60s, 30fps), fully automatic:

  python render.py content/2026-11-12.json --out output/2026-11-12.mp4

Design notes:
  - Frames are drawn with Pillow and piped as rawvideo straight into ffmpeg
    (no intermediate PNG files, low disk usage).
  - ffmpeg resolution order: system PATH  ->  imageio_ffmpeg bundled binary.
    GitHub's ubuntu runners ship ffmpeg; locally `pip install imageio-ffmpeg`
    provides one.
  - No secrets, no network, no voiceover, no upload - pure offline rendering.

Preview mode for quick tests:
  python render.py <json> --preview
    -> 270x480 @ 10fps, first 6 seconds only (renders in seconds).
"""

import json
import math
import re
import shutil
import subprocess
import sys
import wave
from datetime import datetime, timezone
from pathlib import Path

import colorsys

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# Canvas / palette
# ---------------------------------------------------------------------------
BG = (10, 10, 14)
WHITE = (245, 245, 245)
GRAY = (150, 150, 155)
RED = (229, 57, 53)
YELLOW = (255, 214, 64)
DIM = (70, 70, 80)

# Vibrant accent palette. Tuned for a near-black canvas: saturated but kept a
# touch dusty, so the frame reads "premium neon" rather than over-bright.
CYAN = (34, 211, 238)
MAGENTA = (236, 72, 153)
VIOLET = (167, 139, 250)
AMBER = (251, 191, 36)
LIME = (163, 230, 53)
TEAL = (45, 212, 191)
ORANGE = (251, 146, 60)
BLUE = (96, 165, 250)
NAVY = (17, 19, 28)       # speech-bubble fill (one notch above BG)
SLATE = (96, 102, 118)    # neutral lines / axes

# Per-scene accent pairs (A, B): one smooth colour identity per story beat.
SCENE_ACCENTS = [
    (CYAN, VIOLET),       # HOOK
    (MAGENTA, ORANGE),    # SETUP
    (AMBER, CYAN),        # MECHANISM
    (LIME, CYAN),         # PROOF
    (VIOLET, MAGENTA),    # PAYOFF
]

W, H = 1080, 1920
FPS = 30
STROKE = 16            # stickman line thickness at scale 1
MAX_SECONDS = 60.0

# ---------------------------------------------------------------------------
# Fonts
# ---------------------------------------------------------------------------
_FONT_CACHE = {}
_FONT_CANDIDATES = [
    # Windows
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\calibrib.ttf",
    r"C:\Windows\Fonts\ariblk.ttf",
    # Linux (GitHub Actions runners)
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    # macOS
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]
_FONT_PATH = None


def _find_font_path():
    global _FONT_PATH
    if _FONT_PATH is None:
        for c in _FONT_CANDIDATES:
            if Path(c).exists():
                _FONT_PATH = c
                break
        else:
            _FONT_PATH = ""  # fall back to PIL default bitmap font
    return _FONT_PATH


def get_font(size):
    key = size
    if key not in _FONT_CACHE:
        path = _find_font_path()
        if path:
            _FONT_CACHE[key] = ImageFont.truetype(path, size)
        else:
            _FONT_CACHE[key] = ImageFont.load_default()
    return _FONT_CACHE[key]


def text_w(draw, s, font):
    return draw.textlength(s, font=font)


def wrap_line(draw, line, font, max_w):
    words, out, cur = line.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if text_w(draw, trial, font) <= max_w or not cur:
            cur = trial
        else:
            out.append(cur)
            cur = w
    if cur:
        out.append(cur)
    return out or [""]


def fit_text(draw, text, box_w, box_h, max_size=72, min_size=26):
    """Wrap text and shrink until it fits the box. Existing line breaks are
    treated as spaces - the renderer re-wraps optimally for the frame."""
    text = " ".join(text.split()).replace("✗", "").strip()  # red X drawn as graphic
    for size in range(max_size, min_size - 1, -2):
        font = get_font(size)
        lines = []
        for raw in text.split("\n"):
            lines.extend(wrap_line(draw, raw, font, box_w))
        line_h = int(size * 1.3)
        if len(lines) * line_h <= box_h and all(text_w(draw, ln, font) <= box_w for ln in lines):
            return font, lines, line_h
    font = get_font(min_size)
    lines = []
    for raw in text.split("\n"):
        lines.extend(wrap_line(draw, raw, font, box_w))
    return font, lines, int(min_size * 1.3)


def draw_text_block(draw, lines, font, line_h, cx, cy, fill=WHITE, stroke=6):
    """Centered text block with black outline."""
    total = line_h * len(lines)
    y = cy - total // 2
    for ln in lines:
        tw = text_w(draw, ln, font)
        draw.text((cx - tw / 2, y), ln, font=font, fill=fill,
                  stroke_width=stroke, stroke_fill=(0, 0, 0))
        y += line_h


# ---------------------------------------------------------------------------
# Animation helpers
# ---------------------------------------------------------------------------
def ease(t):
    t = min(max(t, 0.0), 1.0)
    return t * t * (3 - 2 * t)


def pulse(t, freq=2.0):
    return (math.sin(t * freq * math.pi * 2) + 1) / 2


def lerp_color(a, b, t):
    """Eased blend between two RGB tuples.

    Interpolates through HSV (hue takes the short arc) instead of raw RGB, so
    distant hues fade through vivid in-between colours rather than muddy grey.
    """
    t = ease(min(max(t, 0.0), 1.0))
    h1, s1, v1 = colorsys.rgb_to_hsv(*(c / 255.0 for c in a))
    h2, s2, v2 = colorsys.rgb_to_hsv(*(c / 255.0 for c in b))
    dh = (h2 - h1) % 1.0
    if dh > 0.5:
        dh -= 1.0
    h = (h1 + dh * t) % 1.0
    s = s1 + (s2 - s1) * t
    v = v1 + (v2 - v1) * t
    r, g, bl = colorsys.hsv_to_rgb(h, s, v)
    return (int(r * 255 + 0.5), int(g * 255 + 0.5), int(bl * 255 + 0.5))


def accent_pair(idx, lt):
    """Accent pair for scene `idx`, with a 0.6s crossfade from the previous
    scene so colours glide instead of jumping at scene cuts."""
    pair = SCENE_ACCENTS[idx % len(SCENE_ACCENTS)]
    if idx > 0 and lt < 0.6:
        prev = SCENE_ACCENTS[(idx - 1) % len(SCENE_ACCENTS)]
        k = lt / 0.6
        return (lerp_color(prev[0], pair[0], k),
                lerp_color(prev[1], pair[1], k))
    return pair


# --- soft glow ---------------------------------------------------------------
# One cached 64x64 radial gradient upscaled per (radius, colour) bucket. No
# Gaussian blur and no full-frame alpha compose, so per-frame cost stays tiny.
_GLOW_CACHE = {}
_GLOW_MAX = 96


def _glow_sprite(radius, color):
    r = max(10, (int(radius) // 6) * 6)
    col = tuple(min(255, max(0, int(c))) // 12 * 12 for c in color)
    key = (r, col)
    spr = _GLOW_CACHE.get(key)
    if spr is not None:
        return spr
    base = 64
    mask_small = Image.new("L", (base, base), 0)
    px = mask_small.load()
    mid = (base - 1) / 2.0
    for y in range(base):
        for x in range(base):
            dist = math.hypot(x - mid, y - mid) / mid
            if dist < 1.0:
                px[x, y] = int(255 * (1.0 - dist) ** 2.6)
    alpha = mask_small.resize((r * 2, r * 2), Image.BICUBIC)
    spr = (Image.new("RGB", (r * 2, r * 2), col), alpha)
    if len(_GLOW_CACHE) >= _GLOW_MAX:
        _GLOW_CACHE.clear()
    _GLOW_CACHE[key] = spr
    return spr


def glow(img, cx, cy, radius, color):
    """Soft coloured halo behind an element (safe no-op for tiny/zero radii)."""
    if img is None or radius <= 0:
        return
    fill, alpha = _glow_sprite(radius, color)
    r = fill.size[0] // 2
    img.paste(fill, (int(cx) - r, int(cy) - r), alpha)


_PROGRESS_STRIP = None


def progress_strip(width=None, height=12):
    """Cached cyan->magenta gradient strip for the timeline bar."""
    global _PROGRESS_STRIP
    width = int(W * 0.84) if width is None else width
    if _PROGRESS_STRIP is None:
        strip = Image.new("RGB", (width, height))
        px = strip.load()
        for x in range(width):
            col = lerp_color(CYAN, MAGENTA, x / max(1, width - 1))
            for y in range(height):
                px[x, y] = col
        _PROGRESS_STRIP = strip
    return _PROGRESS_STRIP


def _gradient_round_border(d, box, radius, c1, c2, width=8, steps=6):
    """Fake a gradient border around a rounded rectangle (cheap + smooth)."""
    x0, y0, x1, y1 = box
    for i in range(steps):
        col = lerp_color(c1, c2, i / max(1, steps - 1))
        inset = i * (width / steps)
        d.rounded_rectangle(
            [x0 + inset, y0 + inset, x1 - inset, y1 - inset],
            radius=max(4, int(radius - inset)), outline=col,
            width=max(2, int(width / steps) + 1))


def _gradient_bar(d, x0, y0, x1, y1, c_top, c_bottom, steps=44):
    """Filled bar with a vertical colour gradient."""
    hgt = max(1.0, y1 - y0)
    for i in range(steps):
        ya = y0 + hgt * i / steps
        yb = y0 + hgt * (i + 1) / steps + 1
        d.rectangle([x0, ya, x1, yb],
                    fill=lerp_color(c_top, c_bottom, i / max(1, steps - 1)))


def scene_window(t, edges=None):
    """Return (start, end, local_t) for the scene containing t."""
    if edges is None:
        edges = SCENE_EDGES
    for s, e in edges:
        if s <= t < e or (e == TRACK_SECONDS and t >= s):
            return s, e, t - s
    return edges[-1][0], edges[-1][1], t - edges[-1][0]


# ---------------------------------------------------------------------------
# Stickman
# ---------------------------------------------------------------------------
def draw_stickman(d, cx, cy, s, pose="idle", t=0.0, emotion="neutral", color=WHITE,
                  accent=None, accent2=None, img=None):
    """cx, cy = head center; s = head radius (scale unit).

    With no `accent`, behaviour is the original single-colour stickman. With
    accents, the body becomes a two-tone gradient, head/limbs pick up vibrant
    accents and a soft halo sits behind the head - while the face stays white
    so expressions stay crisp on the dark canvas.
    """
    a = accent or color
    b = accent2 or a
    face = WHITE if accent else color
    bob = math.sin(t * 2.2) * s * 0.08
    hx, hy = cx, cy + bob
    neck = (hx, hy + s * 1.35)
    hip = (hx, neck[1] + s * 2.1)
    shoulder = (hx, neck[1] + s * 0.35)
    lw = max(6, int(STROKE * s / 40))

    # legs
    if pose == "walk":
        sw = math.sin(t * 5)
        l_leg = (hx - s * 0.9 + sw * s * 0.5, hip[1] + s * 2.3)
        r_leg = (hx + s * 0.9 - sw * s * 0.5, hip[1] + s * 2.3)
    else:
        l_leg = (hx - s * 0.75, hip[1] + s * 2.3)
        r_leg = (hx + s * 0.75, hip[1] + s * 2.3)
    leg_col = lerp_color(a, b, 0.35)
    d.line([hip, l_leg], fill=leg_col, width=lw)
    d.line([hip, r_leg], fill=leg_col, width=lw)

    # arms
    arm_col = b
    if pose == "point":
        d.line([shoulder, (hx - s * 1.5, shoulder[1] + s * 1.6)], fill=arm_col, width=lw)
        d.line([shoulder, (hx + s * 2.6, shoulder[1] - s * 0.1)], fill=arm_col, width=lw)
    elif pose == "shrug":
        d.line([shoulder, (hx - s * 1.6, shoulder[1] - s * 1.1)], fill=arm_col, width=lw)
        d.line([shoulder, (hx + s * 1.6, shoulder[1] - s * 1.1)], fill=arm_col, width=lw)
    elif pose == "think":
        d.line([shoulder, (hx - s * 1.4, shoulder[1] + s * 1.4)], fill=arm_col, width=lw)
        d.line([shoulder, (hx + s * 1.2, shoulder[1] - s * 1.5)], fill=arm_col, width=lw)
    else:  # idle / walk / wave
        d.line([shoulder, (hx - s * 1.5, shoulder[1] + s * 1.7)], fill=arm_col, width=lw)
        d.line([shoulder, (hx + s * 1.5, shoulder[1] + s * 1.7)], fill=arm_col, width=lw)

    # body (three gradient segments) + glowing head
    for i in range(3):
        y0 = neck[1] + (hip[1] - neck[1]) * i / 3
        y1 = neck[1] + (hip[1] - neck[1]) * (i + 1) / 3
        d.line([(hx, y0), (hx, y1)], fill=lerp_color(a, b, i / 2), width=lw)
    glow(img, hx, hy, s * 1.9, a)
    d.ellipse([hx - s, hy - s, hx + s, hy + s],
              outline=lerp_color(a, WHITE, 0.25), width=lw)

    # face (stays white for readability)
    ex, ey = hx + s * 0.35, hy - s * 0.15
    eye = max(2, int(s * 0.14))
    if emotion == "happy":
        d.line([(hx - s * 0.45, ey - s * 0.25), (hx - s * 0.15, ey - s * 0.35)], fill=face, width=max(2, eye - 1))
        d.line([(hx - s * 0.15, ey - s * 0.35), (hx + s * 0.15, ey - s * 0.35)], fill=face, width=max(2, eye - 1))
        d.line([(hx - s * 0.3, ey + s * 0.45), (hx + s * 0.3, ey + s * 0.45)], fill=face, width=max(2, eye - 1))
    else:
        d.ellipse([ex - s * 0.1, ey - s * 0.1, ex + s * 0.1, ey + s * 0.1], fill=face)
        d.ellipse([hx - s * 0.1, ey - s * 0.1, hx + s * 0.1, ey + s * 0.1], fill=face)
        if emotion == "confused":
            d.arc([hx - s * 0.35, ey + s * 0.25, hx + s * 0.35, ey + s * 0.75], 20, 160, fill=face, width=max(2, eye - 1))
        else:
            d.line([(hx - s * 0.3, ey + s * 0.45), (hx + s * 0.3, ey + s * 0.45)], fill=face, width=max(2, eye - 1))


def draw_question_mark(d, cx, cy, s, alpha, img=None):
    """Pulsing '?' above the stickman (HOOK scene), cyan -> violet cycle."""
    f = get_font(int(s * 3.2 * (0.8 + 0.25 * alpha)))
    tw = text_w(d, "?", f)
    col = lerp_color(CYAN, VIOLET, alpha)
    glow(img, cx, cy + s * 1.4, s * 2.0, col)
    d.text((cx - tw / 2, cy), "?", font=f, fill=col,
           stroke_width=6, stroke_fill=(0, 0, 0))


def draw_speech_bubble(d, box, text, scale=1.0, img=None, accents=None):
    """Rounded speech bubble with gradient border + tail (text stays white)."""
    x0, y0, x1, y1 = box
    r = int(48 * scale)
    c1, c2 = accents or (MAGENTA, VIOLET)
    glow(img, (x0 + x1) / 2, (y0 + y1) / 2, max(40, (x1 - x0) * 0.55), c1)
    d.rounded_rectangle([x0, y0, x1, y1], radius=r, fill=NAVY)
    tail = [(x0 + 40, y1 - 4), (x0 - 10, y1 + 90), (x0 + 150, y1 - 4)]
    d.polygon(tail, fill=NAVY)
    _gradient_round_border(d, [x0, y0, x1, y1], r, c1, c2, width=10, steps=7)
    d.line([tail[0], tail[1]], fill=lerp_color(c1, c2, 0.6), width=6)
    d.line([tail[1], tail[2]], fill=c2, width=6)
    font, lines, lh = fit_text(d, text, (x1 - x0) - 80, (y1 - y0) - 60, max_size=52)
    total = lh * len(lines)
    y = (y0 + y1) / 2 - total / 2
    for ln in lines:
        tw = text_w(d, ln, font)
        d.text(((x0 + x1) / 2 - tw / 2, y), ln, font=font, fill=WHITE)
        y += lh


def draw_red_x(d, cx, cy, s, grow, img=None):
    """Big strike-through X (SETUP scene): red -> magenta with a glow pulse."""
    g = max(0.05, grow)
    arm = s * g
    w = max(8, int(22 * g))
    col = lerp_color(RED, MAGENTA, 0.35 + 0.35 * math.sin(g * 2.4))
    glow(img, cx, cy, arm * 1.3, col)
    d.line([(cx - arm, cy - arm), (cx + arm, cy + arm)], fill=col, width=w)
    d.line([(cx - arm, cy + arm), (cx + arm, cy - arm)], fill=col, width=w)


def draw_gear(d, cx, cy, r, angle, color=AMBER, inner=None, hub=None, img=None):
    """Two-tone gear: amber teeth, orange ring, cyan hub (+ soft halo)."""
    inner = inner or ORANGE
    hub = hub or CYAN
    glow(img, cx, cy, r * 1.55, color)
    teeth = 8
    for i in range(teeth):
        a = angle + i * (2 * math.pi / teeth)
        x0, y0 = cx + math.cos(a) * r * 0.78, cy + math.sin(a) * r * 0.78
        x1, y1 = cx + math.cos(a) * r * 1.15, cy + math.sin(a) * r * 1.15
        d.line([x0, y0, x1, y1], fill=color, width=10)
    d.ellipse([cx - r * 0.78, cy - r * 0.78, cx + r * 0.78, cy + r * 0.78],
              outline=lerp_color(color, inner, 0.5), width=10)
    d.ellipse([cx - r * 0.55, cy - r * 0.55, cx + r * 0.55, cy + r * 0.55],
              outline=inner, width=8)
    d.ellipse([cx - r * 0.22, cy - r * 0.22, cx + r * 0.22, cy + r * 0.22],
              outline=hub, width=8)
    d.ellipse([cx - r * 0.08, cy - r * 0.08, cx + r * 0.08, cy + r * 0.08], fill=hub)


def draw_lightbulb(d, cx, cy, r, glow_amt, color=AMBER, img=None):
    """Warm bulb with pulsing halo + two expanding rings (fade-to-BG)."""
    if glow_amt > 0:
        glow(img, cx, cy, r * (1.8 + glow_amt * 0.7), lerp_color(AMBER, ORANGE, glow_amt))
    for k in range(2):
        phase = (glow_amt + k * 0.5) % 1.0
        rr = r * (1.12 + phase * 0.85)
        ring = lerp_color(BG, lerp_color(AMBER, ORANGE, phase), (1.0 - phase) * 0.85)
        d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], outline=ring, width=4)
    d.ellipse([cx - r, cy - r, cx + r, cy + r],
              outline=lerp_color(color, YELLOW, 0.35), width=10)
    d.line([(cx - r * 0.35, cy + r), (cx - r * 0.35, cy + r * 1.35)],
           fill=ORANGE, width=8)
    d.line([(cx + r * 0.35, cy + r), (cx + r * 0.35, cy + r * 1.35)],
           fill=ORANGE, width=8)
    d.line([(cx - r * 0.35, cy + r * 1.35), (cx + r * 0.35, cy + r * 1.35)],
           fill=ORANGE, width=8)
    # filament
    d.line([(cx - r * 0.3, cy + r * 0.15), (cx, cy - r * 0.25)],
           fill=lerp_color(AMBER, WHITE, 0.5), width=5)
    d.line([(cx, cy - r * 0.25), (cx + r * 0.3, cy + r * 0.15)],
           fill=lerp_color(AMBER, WHITE, 0.35), width=5)
    for i in range(3):
        a = -math.pi / 2 + (i - 1) * 0.5
        d.line([(cx + math.cos(a) * r * 1.25, cy + math.sin(a) * r * 1.25),
                (cx + math.cos(a) * r * 1.5, cy + math.sin(a) * r * 1.5)],
               fill=lerp_color(AMBER, ORANGE, 0.5), width=5)


def draw_bars_chart(d, x, y, w, h, t, img=None):
    """Two gradient bars + rising glow-line (PROOF scene)."""
    axis_y = y + h
    d.line([(x, axis_y), (x + w, axis_y)], fill=SLATE, width=6)
    d.line([(x, axis_y), (x, y)], fill=SLATE, width=6)
    b1 = h * (0.35 + 0.05 * math.sin(t * 1.5))
    b2 = h * 0.85
    _gradient_bar(d, x + w * 0.15, axis_y - b1, x + w * 0.4, axis_y, TEAL, LIME)
    _gradient_bar(d, x + w * 0.6, axis_y - b2, x + w * 0.85, axis_y, BLUE, CYAN)
    glow(img, x + w * 0.725, axis_y - b2 * 0.6, b2 * 0.5, CYAN)
    pts = []
    for i in range(5):
        px = x + w * (0.15 + 0.16 * i)
        py = axis_y - b1 - (b2 - b1) * ease(i / 4) * 0.9 - 20
        pts.append((px, py))
    for i in range(len(pts) - 1):
        d.line([pts[i], pts[i + 1]], fill=lerp_color(CYAN, MAGENTA, i / 3), width=8)
    for i, (px, py) in enumerate(pts):
        col = lerp_color(CYAN, MAGENTA, i / 4)
        glow(img, px, py, 26, col)
        d.ellipse([px - 6, py - 6, px + 6, py + 6], fill=WHITE)


def draw_label(d, cx, cy, text, color=GRAY, size=40):
    f = get_font(size)
    tw = text_w(d, text, f)
    d.text((cx - tw / 2, cy), text, font=f, fill=color)


# ---------------------------------------------------------------------------
# Scene renderers: each returns nothing; draws onto the frame at local time lt
# ---------------------------------------------------------------------------
def scene_hook(d, pkg, lt, dur, t, img=None, accents=None):
    a, b = accents or SCENE_ACCENTS[0]
    s = 70
    cx, cy = W // 2, 1250
    glow(img, cx, cy + s * 1.2, s * 3.4, lerp_color(a, b, 0.35))
    draw_stickman(d, cx, cy, s, pose="idle", t=t, emotion="neutral",
                  accent=a, accent2=b, img=img)
    draw_question_mark(d, cx, cy - s * 3.4, s, pulse(lt, 1.2), img=img)


def scene_setup(d, pkg, lt, dur, t, img=None, accents=None):
    a, b = accents or SCENE_ACCENTS[1]
    s = 70
    cx, cy = 330, 1250
    draw_stickman(d, cx, cy, s, pose="shrug" if lt < dur * 0.7 else "think",
                  t=t, emotion="confused" if lt > 1.0 else "neutral",
                  accent=a, accent2=b, img=img)
    box = (430, 420, 1010, 760)
    draw_speech_bubble(d, box, pkg["scenes"][1]["overlay"], img=img, accents=(a, b))
    strike = ease((lt - dur * 0.4) / 1.2)          # X grows in at 40% of scene
    if strike > 0:
        draw_red_x(d, (box[0] + box[2]) / 2, (box[1] + box[3]) / 2, 210, strike,
                   img=img)


def scene_mechanism(d, pkg, lt, dur, t, img=None, accents=None):
    a, b = accents or SCENE_ACCENTS[2]
    s = 62
    # split screen
    d.line([(W // 2, 330), (W // 2, 1700)], fill=SLATE, width=4)
    draw_stickman(d, 270, 1150, s, pose="idle", t=t, emotion="neutral",
                  accent=a, accent2=b, img=img)
    draw_stickman(d, W - 270, 1150, s, pose="point", t=t, emotion="happy",
                  accent=b, accent2=a, img=img)
    # left: auto-pilot gears
    draw_gear(d, 190, 800, 64, t * 1.6, color=a, inner=ORANGE, hub=b, img=img)
    draw_gear(d, 330, 720, 46, -t * 2.2, color=lerp_color(a, b, 0.5),
              inner=MAGENTA, hub=WHITE, img=img)
    draw_label(d, 260, 600, "AUTO-PILOT", color=a)
    # right: insight lightbulb
    draw_lightbulb(d, W - 270, 770, 56, pulse(lt, 0.8), color=AMBER, img=img)
    draw_label(d, W - 270, 580, "INSIGHT", color=b)
    # dashed synapse between the two halves (gradient)
    for k in range(5):
        x = 420 + k * 58
        d.line([(x, 890), (x + 30, 890)], fill=lerp_color(a, b, k / 4), width=6)


def scene_proof(d, pkg, lt, dur, t, img=None, accents=None):
    a, b = accents or SCENE_ACCENTS[3]
    s = 66
    cx, cy = 300, 1280
    draw_stickman(d, cx, cy, s, pose="point", t=t, emotion="happy",
                  accent=a, accent2=b, img=img)
    draw_bars_chart(d, 460, 560, 480, 400, t, img=img)
    draw_label(d, 700, 500, "THE EVIDENCE", color=a)


def scene_payoff(d, pkg, lt, dur, t, img=None, accents=None):
    a, b = accents or SCENE_ACCENTS[4]
    s = 70
    cx, cy = W // 2, 1150
    glow(img, cx, cy + s * 1.0, s * 3.2, lerp_color(a, b, 0.4))
    draw_stickman(d, cx, cy, s, pose="idle", t=t, emotion="happy",
                  accent=a, accent2=b, img=img)
    # prop: phone in hand (right side) with gradient border + soft screen glow
    ph = (cx + s * 1.9, cy + s * 1.4)
    pbox = [ph[0] - 22, ph[1] - 46, ph[0] + 22, ph[1] + 46]
    d.rounded_rectangle(pbox, radius=12, fill=NAVY)
    _gradient_round_border(d, pbox, 12, a, b, width=8, steps=4)
    d.rectangle([ph[0] - 11, ph[1] - 32, ph[0] + 11, ph[1] + 18],
                fill=lerp_color(a, b, 0.5))
    # MINDFORGE logo fade-in during last 5s (white text + coloured halo)
    fade = ease((lt - (dur - 5)) / 2.5)
    if fade > 0:
        f = get_font(int(88 * (0.7 + 0.3 * fade)))
        tw = text_w(d, "MINDFORGE", f)
        glow(img, W / 2, 1706, int(110 + 250 * fade), lerp_color(a, b, 0.35))
        d.text(((W - tw) / 2, 1660), "MINDFORGE", font=f, fill=WHITE,
               stroke_width=6, stroke_fill=(0, 0, 0))


SCENE_FUNCS = [scene_hook, scene_setup, scene_mechanism, scene_proof, scene_payoff]
SCENE_EDGES = []  # set by render_video(); used only as a fallback default
TRACK_SECONDS = MAX_SECONDS  # final video length (adaptive narration may be shorter)

# ---------------------------------------------------------------------------
# Frame rendering
# ---------------------------------------------------------------------------
def parse_scenes(pkg):
    """Read 'time': '0:15 - 0:32' entries -> [(start, end), ...] in seconds."""
    edges = []
    for sc in pkg["scenes"]:
        m = re.findall(r"(\d+):(\d+(?:\.\d+)?)", sc["time"])
        if len(m) != 2:
            raise ValueError(f"Unparseable scene time: {sc['time']!r}")
        start = int(m[0][0]) * 60 + float(m[0][1])
        end = int(m[1][0]) * 60 + float(m[1][1])
        edges.append((start, end))
    edges.sort()
    if edges[0][0] != 0:
        edges.insert(0, (0.0, edges[0][1]))
    return edges


def render_frame(pkg, edges, scene_texts, t, size=(W, H), layouts=None):
    """Draw one complete frame at global time t (drawn at full res, then
    downscaled if a smaller preview size is requested)."""
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    start, end, lt = scene_window(t, edges)
    dur = end - start
    idx = edges.index((start, end))

    # overall fade at scene edges (crossfade-to-black transitions)
    fade_in = ease(lt / 0.4)
    fade_out = 1 - ease((lt - (dur - 0.4)) / 0.4)
    fade = min(fade_in, fade_out)

    accents = accent_pair(idx, lt)
    SCENE_FUNCS[idx](d, pkg, lt, dur, t, img=img, accents=accents)

    # overlay text for the active scene (scene 2 shows it inside the speech
    # bubble instead - drawing both would duplicate the same words)
    text = scene_texts[idx]
    if text and idx != 1:
        if layouts is not None:
            font, lines, lh = layouts[idx]
        else:
            font, lines, lh = fit_text(d, text, int(W * 0.86), int(H * 0.26), max_size=66)
        draw_text_block(d, lines, font, lh, W // 2, int(H * 0.16))

    # progress bar (cyan -> magenta gradient + thin glow line)
    prog = min(1.0, t / (TRACK_SECONDS or MAX_SECONDS))
    bx0, by0 = int(W * 0.08), H - 30
    bx1 = bx0 + int(int(W * 0.84) * prog)
    if bx1 > bx0:
        strip = progress_strip()
        img.paste(strip.crop((0, 0, bx1 - bx0, 12)), (bx0, by0))
        d.line([(bx0, by0 - 4), (bx1, by0 - 4)],
               fill=lerp_color(CYAN, MAGENTA, prog), width=3)

    if fade < 1.0:
        img = Image.blend(Image.new("RGB", (W, H), BG), img, max(0.05, fade))
    if size != (W, H):
        img = img.resize(size, Image.LANCZOS)
    return img


def resolve_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise RuntimeError(
            "ffmpeg not found. On GitHub Actions it is preinstalled; "
            "locally run: pip install imageio-ffmpeg"
        )


def probe_audio_duration(path):
    """Return the duration of a WAV/MP3/M4A in seconds, or None."""
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate())
    except Exception:
        pass
    try:
        probe = subprocess.run([resolve_ffmpeg(), "-hide_banner", "-i",
                                str(path)], capture_output=True, text=True,
                               timeout=60)
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.?\d*)",
                          probe.stderr)
        if match:
            return (int(match.group(1)) * 3600 + int(match.group(2)) * 60
                    + float(match.group(3)))
    except Exception:
        return None
    return None


def _load_timing(timing):
    if isinstance(timing, dict):
        return timing
    if timing:
        try:
            return json.loads(Path(timing).read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def _timing_windows(timing):
    windows = []
    for item in (timing or {}).get("windows") or []:
        try:
            start, end = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            return []
        windows.append((start, end))
    return windows


def _timing_matches(a, b, tolerance=0.05):
    """True when two timing records describe the same scene edges."""
    if not a or not b:
        return True
    wa, wb = _timing_windows(a), _timing_windows(b)
    if len(wa) != len(wb):
        return False
    for (a0, a1), (b0, b1) in zip(wa, wb):
        if abs(a0 - b0) > tolerance or abs(a1 - b1) > tolerance:
            return False
    ta, tb = a.get("total_seconds"), b.get("total_seconds")
    if ta is not None and tb is not None:
        if abs(float(ta) - float(tb)) > tolerance:
            return False
    return True


def render_video(pkg, out_path, width=W, height=H, fps=FPS, max_t=None,
                 preset="medium", crf="20", audio_path=None, timing=None):
    global SCENE_EDGES, TRACK_SECONDS
    edges = parse_scenes(pkg)
    total_default = MAX_SECONDS

    pkg_timing = _load_timing(pkg.get("timing")) if pkg.get("timing") else None
    explicit_timing = _load_timing(timing) if timing else None
    sibling_timing = None
    if audio_path:
        # narrator.py writes timing.json next to narration.wav. Picking it up
        # automatically keeps the existing workflow (no new render flag).
        sibling = Path(audio_path).parent / "timing.json"
        if sibling.exists():
            sibling_timing = _load_timing(sibling)

    # The package and its sibling timing.json must tell the same story. A stale
    # package is a real bug: fail loudly instead of rendering a contradiction.
    if pkg_timing and sibling_timing and not _timing_matches(pkg_timing,
                                                             sibling_timing):
        raise ValueError(
            "package timing contradicts sibling timing.json "
            "(package %.3fs vs timing.json %.3fs); regenerate the package "
            "or pass an explicit --timing file"
            % (float(pkg_timing.get("total_seconds") or 0.0),
               float(sibling_timing.get("total_seconds") or 0.0)))
    if pkg_timing and pkg.get("duration_seconds") is not None:
        pkg_total = float(pkg["duration_seconds"])
        timing_total = float(pkg_timing.get("total_seconds") or pkg_total)
        if abs(pkg_total - timing_total) > 0.05:
            raise ValueError(
                "package duration_seconds (%.3fs) contradicts package timing "
                "(%.3fs)" % (pkg_total, timing_total))

    timing = explicit_timing or pkg_timing or sibling_timing
    if timing:
        windows = _timing_windows(timing)
        if len(windows) == len(pkg["scenes"]):
            edges = sorted(windows)
            total_default = float(timing.get("total_seconds")
                                  or windows[-1][1])
        else:
            timing = None
    if not timing and audio_path:
        audio_duration = probe_audio_duration(audio_path)
        if audio_duration and audio_duration > 0.1:
            total_default = min(MAX_SECONDS, audio_duration)
            if abs(total_default - MAX_SECONDS) > 0.05:
                scale = total_default / MAX_SECONDS
                edges = [(start * scale, end * scale) for start, end in edges]
    total_default = min(MAX_SECONDS, max(0.1, total_default))
    SCENE_EDGES = edges
    TRACK_SECONDS = total_default
    scene_texts = [sc.get("overlay", "") for sc in pkg["scenes"]]
    # Precompute per-scene text layouts once (huge speedup: no per-frame
    # font-size search or word wrapping).
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    layouts = [
        fit_text(probe, txt, int(W * 0.86), int(H * 0.26), max_size=66) if txt else None
        for txt in scene_texts
    ]
    total = min(max_t if max_t is not None else total_default, total_default)
    frames = int(total * fps)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Phase 2: build ONE ffmpeg command - silent (-an) or with narration muxed.
    cmd = [
        resolve_ffmpeg(), "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}", "-r", str(fps), "-i", "-",
    ]
    if audio_path:
        # Mux narration: -shortest keeps the 60.00s duration exact (video is
        # exactly 60s and the narration track is built to 60s as well).
        cmd += [
            "-i", str(audio_path),
            "-map", "0:v", "-map", "1:a",
            "-c:v", "libx264", "-preset", preset, "-crf", crf,
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            "-c:a", "aac", "-b:a", "160k",
            "-shortest",
            str(out_path),
        ]
    else:
        cmd += [
            "-an", "-c:v", "libx264", "-preset", preset, "-crf", crf,
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(out_path),
        ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        for i in range(frames):
            img = render_frame(pkg, edges, scene_texts, i / fps, size=(width, height), layouts=layouts)
            proc.stdin.write(img.tobytes())
        proc.stdin.close()
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
    stderr = proc.stderr.read().decode(errors="replace")
    proc.stderr.close()
    if proc.wait() != 0:
        raise RuntimeError(f"ffmpeg failed:\n{stderr[-2000:]}")
    return out_path, frames


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def default_json_path():
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return ROOT / "content" / f"{date}.json"


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    flags = {a for a in argv[1:] if a.startswith("--")}
    json_path = Path(args[0]) if args else default_json_path()
    if not json_path.exists():
        print(f"[error] JSON not found: {json_path}", file=sys.stderr)
        return 1
    pkg = json.loads(json_path.read_text(encoding="utf-8"))

    preview = "--preview" in flags
    audio = {}
    for a in argv[1:]:
        if a.startswith("--audio="):
            p = Path(a.split("=", 1)[1])
            if not p.exists():
                print(f"[error] narration audio not found: {p}", file=sys.stderr)
                return 1
            audio["audio_path"] = p
        elif a.startswith("--timing="):
            p = Path(a.split("=", 1)[1])
            if not p.exists():
                print(f"[error] timing file not found: {p}", file=sys.stderr)
                return 1
            audio["timing"] = p
    if preview:
        out = ROOT / "output" / f"preview_{json_path.stem}.mp4"
        render_video(pkg, out, width=270, height=480, fps=10, max_t=6.0,
                     preset="ultrafast", crf="28", **audio)
    else:
        out = Path(args[1]) if len(args) > 1 else ROOT / "output" / f"{json_path.stem}.mp4"
        render_video(pkg, out, **audio)

    print(f"[ok] rendered {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
