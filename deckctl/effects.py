"""What the animated background can show. backdrop.py puts it on the deck.

To add an effect, write a function with `@effect("name", [colors])`. It gets a
`Painter` and `t`, which runs 0 → 1 over one loop, so anything built from whole
turns of `t` loops without a seam. Icons sit in the middle of the keys, so what
happens at their edges and across several keys shows best.
"""

from __future__ import annotations

import math
import random
from functools import lru_cache
from typing import Callable, NamedTuple

from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter, ImageFont, ImageOps

from .render import _font_path

# Size of a key and the space between two, in key pixels. The space is part of
# the picture, so shapes cross it in a straight line.
KEY, KEY_GAP = 72, 36

Color = tuple[int, int, int]


class Scene(NamedTuple):
    """What an effect can know about the keys in front of it. Only effects
    registered with `follows` get one filled in."""
    # follows="music": the album art's main colours, and whether music is playing.
    palette: tuple[Color, ...] = ()
    playing: bool = True
    # follows="keys": each icon's main colour; () for a white icon, None for an
    # unused key.
    keys: tuple[Color | tuple[()] | None, ...] = ()


@lru_cache(maxsize=256)
def _glow(rx: int, ry: int, color: Color) -> Image.Image:
    """A soft blob: `color` in the middle, fading to black at the edge.

    Has one black pixel around it, which `Painter.glow` needs to shift it.
    """
    # The gradient is 0 in the middle and only reaches 255 in the corners, so
    # scale it to end at the sides. The cosine lets the edge fade out with no rim.
    gradient = Image.radial_gradient("L")
    side = gradient.getpixel((0, gradient.height // 2))
    falloff = gradient.point([
        round(255 * (0.5 + 0.5 * math.cos(math.pi * min(1.0, v / side))))
        for v in range(256)
    ])
    falloff = falloff.resize((max(1, rx * 2), max(1, ry * 2)), Image.Resampling.BILINEAR)
    falloff = ImageOps.expand(falloff, 1)
    black = Image.new("L", falloff.size)
    return Image.merge("RGB", [
        Image.blend(black, falloff, channel / 255) for channel in color
    ])


class Painter:
    """A black canvas that light is added to. Positions run 0 → 1 across the deck."""

    def __init__(self, size: tuple[int, int], colors: list[Color], scale: int = 1,
                 scene: Scene = Scene()):
        self.image = Image.new("RGB", (size[0] // scale, size[1] // scale))
        self.colors = colors
        self.scene = scene

    def color(self, i: int) -> Color:
        return self.colors[i % len(self.colors)]

    def glow(self, x: float, y: float, rx: float, ry: float | None = None,
             color: Color = (255, 255, 255), strength: float = 1.0) -> None:
        """Add a soft blob at (x, y). Radii are in units of the deck's height."""
        w, h = self.image.size
        wide, tall = round(rx * h) + 1, round((ry or rx) * h) + 1
        if (strength <= 0 or not -wide < x * w < w + wide
                or not -tall < y * h < h + tall):
            return
        sprite = _glow(round(rx * h), round((ry or rx) * h), color)
        # Land between pixels. One pixel here can be several on the deck, so snapping
        # to whole ones makes slow movement visibly stutter.
        left, top = x * w - sprite.width / 2, y * h - sprite.height / 2
        dx, dy = left % 1, top % 1
        sprite = sprite.resize(
            (sprite.width - 1, sprite.height - 1), Image.Resampling.BILINEAR,
            box=(1 - dx, 1 - dy, sprite.width - dx, sprite.height - dy),
        )
        left, top = math.floor(left) + 1, math.floor(top) + 1
        box = (max(0, left), max(0, top),
               min(w, left + sprite.width), min(h, top + sprite.height))
        if box[0] >= box[2] or box[1] >= box[3]:
            return
        part = sprite.crop((box[0] - left, box[1] - top, box[2] - left, box[3] - top))
        part = dim(part, strength)
        self.image.paste(ImageChops.add(self.image.crop(box), part), box)

    def light(self, mask: Image.Image, color: Color, strength: float = 1.0) -> None:
        """Add `color` everywhere, as bright as `mask` ("L", any size) says."""
        if mask.size != self.image.size:
            mask = mask.resize(self.image.size, Image.Resampling.BILINEAR)
        layer = Image.merge("RGB", [
            mask.point([min(255, round(v * strength * c / 255)) for v in range(256)])
            for c in color
        ])
        self.image = ImageChops.add(self.image, layer)

    def stamp(self, sprite: Image.Image, x: float, y: float, zoom: float = 1.0,
              strength: float = 1.0) -> None:
        """Put an RGBA picture on top, centred at (x, y) in canvas pixels."""
        if zoom != 1.0:
            sprite = sprite.resize((max(1, round(sprite.width * zoom)), max(1, round(sprite.height * zoom))),
                                   Image.Resampling.BILINEAR)
        alpha = sprite.getchannel("A")
        if strength < 1.0:
            alpha = alpha.point([round(v * max(0.0, strength)) for v in range(256)])
        self.image.paste(sprite.convert("RGB"),
                         (round(x - sprite.width / 2), round(y - sprite.height / 2)), alpha)


def dim(image: Image.Image, level: float) -> Image.Image:
    return image.point([min(255, round(v * level)) for v in range(256)] * 3)


class Effect(NamedTuple):
    paint: Callable[[Painter, float], None]
    colors: list[Color]
    fps: float
    loop: float
    scale: int
    follows: str


EFFECTS: dict[str, Effect] = {}


def effect(name: str, colors: list[str], fps: float = 15, loop: float = 20, scale: int = 4,
           follows: str = ""):
    """Register an effect.

    fps    things that move need about 15 to look smooth; ones that only fade
           in place get by on 5
    loop   seconds until it repeats
    scale  paint at 1/scale of full size: 4 for soft shapes, 1 for sharp ones
    follows  "music" or "keys": which part of `p.scene` it reads
    """
    def deco(fn: Callable[[Painter, float], None]):
        EFFECTS[name] = Effect(fn, [rgb(c) for c in colors], fps, loop, scale, follows)
        return fn
    return deco


def rgb(color: str) -> Color:
    return ImageColor.getrgb(color)[:3]  # type: ignore[return-value]


def _wave(t: float, turns: int = 1, phase: float = 0.0) -> float:
    """-1 → 1 → -1, `turns` times per loop."""
    return math.sin(math.tau * (turns * t + phase))


@effect("aurora", ["#1fd6a0", "#7a4dff", "#1f8fff", "#d63fa8"])
def _aurora(p: Painter, t: float) -> None:
    """Wide ribbons of colour drifting past each other."""
    for i in range(6):
        phase = i * 0.37
        p.glow(
            x=(i + 0.5) / 6 + 0.16 * _wave(t, 1, phase),
            y=0.5 + 0.38 * _wave(t, 1 + i % 2, phase * 2),
            rx=0.6, ry=0.55,
            color=p.color(i),
            strength=0.7 + 0.2 * _wave(t, 2, phase),
        )


@effect("stars", ["#ffffff", "#9fc4ff", "#ffd9a0"], fps=5)
def _stars(p: Painter, t: float) -> None:
    """A still night sky where each star twinkles at its own pace."""
    p.glow(0.3, 0.2, 1.1, 0.7, (40, 50, 130), 0.6)
    p.glow(0.8, 0.9, 1.0, 0.6, (80, 30, 110), 0.6)
    rng = random.Random(7)
    for i in range(80):
        x, y, size = rng.random(), rng.random(), rng.uniform(0.02, 0.05)
        twinkle = _wave(t, rng.randint(1, 4), rng.random())
        p.glow(x, y, size, color=p.color(i), strength=0.6 + 0.4 * twinkle)


@effect("embers", ["#ff7a1a", "#ff3d1a", "#ffb340"])
def _embers(p: Painter, t: float) -> None:
    """Sparks rising off a warm glow along the bottom."""
    for i in range(4):
        p.glow((i + 0.5) / 4, 1.05, 0.55, 0.4, (200, 50, 10),
               0.6 + 0.2 * _wave(t, 2, i * 0.3))
    rng = random.Random(3)
    for i in range(34):
        x, size, start = rng.random(), rng.uniform(0.03, 0.08), rng.random()
        rise = (t * rng.randint(1, 2) + start) % 1.0
        sway = 0.02 * _wave(t, rng.randint(2, 4), start)
        p.glow(x + sway, 1.1 - 1.2 * rise, size, color=p.color(i), strength=1 - rise)


# ─── maps ─────────────────────────────────────────────────────────────────
#
# A map holds one number per pixel, worked out once: how far it is from a point,
# or where it lies on a spiral. Running it through a different lookup table each
# frame moves rings or arms perfectly smoothly for almost no work.


@lru_cache(maxsize=16)
def _distance_map(size: tuple[int, int], cx: float, cy: float) -> Image.Image:
    """0 at (cx, cy), 255 at one deck width away."""
    w, h = size
    return _image("L", size, [
        min(255, round(255 * math.hypot(x / w - cx, (y - cy * h) / w)))
        for y in range(h) for x in range(w)
    ])


@lru_cache(maxsize=16)
def _angle_map(size: tuple[int, int], cx: float, cy: float,
               arms: int = 1, twist: float = 0.0) -> Image.Image:
    """Turns around (cx, cy), 0-255 per arm; `twist` winds them into a spiral."""
    w, h = size
    out = []
    for y in range(h):
        for x in range(w):
            dx, dy = x / w - cx, (y - cy * h) / w
            turn = math.atan2(dy, dx) / math.tau * arms
            out.append(int(256 * ((turn + twist * math.sqrt(math.hypot(dx, dy))) % 1.0)) & 255)
    return _image("L", size, out)


def _image(mode: str, size: tuple[int, int], values: list[int]) -> Image.Image:
    return Image.frombytes(mode, size, bytes(values))


def _bump(x: float, width: float) -> float:
    return math.exp(-(x / width) ** 2)


def _ease(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * (3 - 2 * x)


# ─── one per kind of page ─────────────────────────────────────────────────


@effect("equalizer", ["#19d3a2", "#2aa8ff", "#b04dff"], loop=16, scale=1, follows="music")
def _equalizer(p: Painter, t: float) -> None:
    """Hi-fi level meters, thumping at 120 bpm. They take the album's colours, and
    drop to a dim bottom row while nothing plays."""
    w, h = p.image.size
    cols, rows = w // 12, h // 9
    rng = random.Random(5)
    beat = (t * 32) % 1.0
    cells = [(0, 0, 0)] * (cols * rows)
    for c in range(cols):
        side = abs(c / (cols - 1) - 0.5) * 2  # bass in the middle
        wobble = sum(_wave(t, rng.randint(5, 24), rng.random()) for _ in range(3)) / 3
        level = 0.30 + 0.42 * (1 - side) * math.exp(-3 * beat) + 0.22 * wobble + 0.1 * side
        if not p.scene.playing:
            level = 1.5 / rows
        for r in range(rows):
            lit = max(0.0, min(1.0, level * rows - r))
            if lit:
                a, b = p.color(int(2 * r / rows)), p.color(int(2 * r / rows) + 1)
                m = (2 * r / rows) % 1.0
                cells[(rows - 1 - r) * cols + c] = tuple(
                    round(lit * (x + (y - x) * m)) for x, y in zip(a, b))
    small = Image.new("RGB", (cols, rows))
    small.putdata(cells)
    p.image = ImageChops.multiply(small.resize((w, h), Image.Resampling.NEAREST), _grid(p.image.size))


@lru_cache(maxsize=4)
def _grid(size: tuple[int, int]) -> Image.Image:
    grid = Image.new("RGB", size)
    draw = ImageDraw.Draw(grid)
    for x in range(0, size[0], 12):
        for y in range(0, size[1], 9):
            draw.rectangle((x + 1, y + 1, x + 9, y + 6), fill=(255, 255, 255))
    return grid


@effect("waves", ["#17c3ff", "#7a5cff", "#ff4fa0"], loop=16)
def _waves(p: Painter, t: float) -> None:
    """Sound waves: three ribbons sliding through each other."""
    for i in range(3):
        for k in range(43):
            x = k / 42
            swell = 0.55 + 0.45 * _wave(t, 1 + i, x * 0.7 + i * 0.3)
            y = 0.5 + 0.3 * swell * math.sin(math.tau * (x * (1.2 + 0.4 * i) - t * (2 + i) + i / 3))
            p.glow(x, y, 0.055, color=p.color(i), strength=0.55)


@effect("sonar", ["#2a8cff", "#7fd4ff"], loop=12, scale=2)
def _sonar(p: Painter, t: float) -> None:
    """Rings spread from the middle and light up whatever they pass."""
    size = p.image.size
    table = []
    for v in range(256):
        d = v / 255
        ring = 0.0
        for k in range(3):
            behind = ((t * 3 + k / 3) % 1.0) * 0.75 - d
            if behind > -0.02:
                ring += math.exp(-max(0.0, behind) / 0.05) * _ease((behind + 0.02) / 0.02)
        table.append(min(255, round(255 * ring * (1 - d / 0.75) if d < 0.75 else 0)))
    p.light(_distance_map(size, 0.5, 0.5).point(table), p.color(0), 1.5)
    rng = random.Random(11)
    for _ in range(9):
        x, y = rng.uniform(0.03, 0.97), rng.uniform(0.05, 0.95)
        d = math.hypot(x - 0.5, (y - 0.5) * size[1] / size[0])
        since = min(((t * 3 + k / 3) % 1.0 - d / 0.75) % 1.0 for k in range(3))
        p.glow(x, y, 0.05, color=p.color(1), strength=2 * math.exp(-since / 0.15))


@effect("portal", ["#39ff6a", "#1fa8a0", "#8a4dff"], loop=16)
def _portal(p: Painter, t: float) -> None:
    """A fel-green portal turning slowly, with a bright heart."""
    size = p.image.size
    near = _distance_map(size, 0.5, 0.5)
    for arms, twist, turns, color, sharp in (
        (3, 3.6, 2, p.color(0), 3), (2, 2.6, 1, p.color(2), 2), (5, 4.6, 3, p.color(1), 4),
    ):
        table = [round(255 * (0.5 + 0.5 * math.cos(math.tau * (v / 256 - t * turns))) ** sharp)
                 for v in range(256)]
        fade = near.point([round(255 * max(0.0, 1 - v / 165) ** 1.2) for v in range(256)])
        p.light(ImageChops.multiply(_angle_map(size, 0.5, 0.5, arms, -twist).point(table), fade),
                color, 0.8)
    p.glow(0.5, 0.5, 0.35, color=p.color(0), strength=0.5 + 0.15 * _wave(t, 4))


@effect("tiles", ["#3f8cff", "#29c7a0", "#b25cff", "#ff9d3f"], loop=20, scale=2)
def _tiles(p: Painter, t: float) -> None:
    """Four windows that keep re-tiling themselves, one of them focused."""
    layouts = [
        [(0, 0, .5, 1), (.5, 0, 1, .5), (.5, .5, .75, 1), (.75, .5, 1, 1)],
        [(0, 0, .6, .65), (.6, 0, 1, .65), (0, .65, .4, 1), (.4, .65, 1, 1)],
        [(0, 0, .25, 1), (.25, 0, .5, 1), (.5, 0, .75, 1), (.75, 0, 1, 1)],
        [(0, .5, .3, 1), (.3, 0, 1, 1), (0, 0, .3, .25), (0, .25, .3, .5)],
    ]
    at = t * len(layouts)
    now, move = int(at) % len(layouts), _ease((at % 1.0 - 0.8) / 0.2)
    for i in range(4):
        a, b = layouts[now][i], layouts[(now + 1) % len(layouts)][i]
        focus = (1 - move) * (now == i) + move * ((now + 1) % 4 == i)
        _window(p, tuple(m + (n - m) * move for m, n in zip(a, b)), p.color(i), 0.09 + 0.09 * focus,
                0.45 + 0.55 * focus)


def _window(p: Painter, box, color: Color, fill: float, border: float) -> None:
    """A filled rectangle with a glowing border. Edges may fall between pixels."""
    size = p.image.size
    inside, edge = [], []
    for axis in (0, 1):
        n = size[axis]
        lo, hi = box[axis] * n + 2, box[axis + 2] * n - 2
        cover, shine = [], []
        for v in range(n):
            into = min(v + 0.5 - lo, hi - v - 0.5)
            cover.append(round(255 * max(0.0, min(1.0, into + 0.5))))
            shine.append(round(255 * (1.0 if into < 1.5 else math.exp(-(into - 1.5) / 3))))
        line = (n, 1) if axis == 0 else (1, n)
        inside.append(_image("L", line, cover).resize(size, Image.Resampling.NEAREST))
        edge.append(_image("L", line, shine).resize(size, Image.Resampling.NEAREST))
    area = ImageChops.multiply(*inside)
    p.light(area, color, fill)
    p.light(ImageChops.multiply(area, ImageChops.lighter(*edge)), color, border)


@effect("city", ["#ffcf7a", "#ffe9bd", "#8fc7ff"], fps=8, loop=24, scale=1)
def _city(p: Painter, t: float) -> None:
    """Home at night: a skyline where people come and go."""
    w, h = p.image.size
    for y, color in ((0.0, (26, 22, 70)), (0.75, (90, 40, 80))):
        p.glow(0.5, y, 1.6, 0.6, color, 0.7)
    rng = random.Random(4)
    for _ in range(26):
        x, y = rng.randrange(w), rng.randrange(h // 3)
        level = round(110 + 60 * _wave(t, rng.randint(1, 4), rng.random()))
        p.image.paste((level, level, level), (x, y, x + 2, y + 2))
    draw = ImageDraw.Draw(p.image)
    x = -10
    while x < w:
        width, height = rng.choice((44, 56, 68, 80)), rng.randint(h // 3, h * 7 // 8)
        draw.rectangle((x, h - height, x + width - 3, h), fill=(16, 18, 40))
        for wx in range(x + 6, x + width - 10, 12):
            for wy in range(h - height + 8, h - 4, 15):
                start, stay, kind = rng.random(), rng.choice((0, 0, .3, .5, .7, 1)), rng.random()
                on = 1.0 if stay == 1 else _ease(((t - start) % 1.0) / 0.03) * (
                    1 - _ease((((t - start) % 1.0) - stay) / 0.03))
                color = p.color(0 if kind < .6 else 1 if kind < .85 else 2)
                draw.rectangle((wx, wy, wx + 6, wy + 8), fill=tuple(
                    round(a + (b - a) * on * 0.85) for a, b in zip((24, 27, 54), color)))
        x += width


@effect("matrix", ["#22ff66", "#d8ffe0"], fps=12, loop=16, scale=1)
def _matrix(p: Painter, t: float) -> None:
    """Falling code."""
    w, h = p.image.size
    cols, rows = w // 12, h // 14 + 1
    rng = random.Random(9)
    green, white = p.color(0), p.color(1)
    cells = [(0, 0, 0)] * (cols * rows)
    for c in range(cols):
        for _ in range(2):
            laps, start, tail = rng.randint(2, 5), rng.random(), rng.randint(7, 14)
            head = ((t * laps + start) % 1.0) * (rows + tail)
            for r in range(rows):
                behind = head - r
                if 0 <= behind < tail:
                    level = min(1.0, 1.25 * (1 - behind / tail))
                    color = white if behind < 1 else green
                    cells[r * cols + c] = tuple(round(level * v) for v in color)
    small = Image.new("RGB", (cols, rows))
    small.putdata(cells)
    light = small.resize((cols * 12, rows * 14), Image.Resampling.NEAREST).crop((0, 0, w, h))
    p.image = ImageChops.multiply(light, _glyphs(p.image.size))


@lru_cache(maxsize=2)
def _glyphs(size: tuple[int, int]) -> Image.Image:
    out = Image.new("RGB", size)
    draw = ImageDraw.Draw(out)
    path = _font_path("monospace")
    font = ImageFont.truetype(path, 14) if path else ImageFont.load_default()
    rng = random.Random(1)
    letters = "0123456789ΔΘΛΞΠΣΦΨΩЖДЭЮЯ∑∂∫≈≠¥§¶{}[]<>=+*#%&$"
    for x in range(0, size[0], 12):
        for y in range(0, size[1], 14):
            draw.text((x + 6, y + 7), rng.choice(letters), font=font, fill=(255, 255, 255), anchor="mm")
    return out


@effect("warp", ["#ffffff", "#8fb8ff", "#c9a0ff"], loop=12, scale=3)
def _warp(p: Painter, t: float) -> None:
    """Stars streaming past, as if every app were a jump away."""
    p.glow(0.5, 0.5, 0.9, 0.6, (30, 30, 110), 0.5)
    rng = random.Random(21)
    ratio = p.image.width / p.image.height
    for i in range(55):
        angle, start, laps = rng.random() * math.tau, rng.random(), rng.randint(2, 4)
        for k in range(4):
            out = (t * laps + start) % 1.0 - k * 0.010
            if out <= 0:
                continue
            r = 0.08 + 1.1 * out ** 2.2
            p.glow(0.5 + r * math.cos(angle) / ratio * 1.2, 0.5 + r * math.sin(angle),
                   0.012 + 0.018 * out, color=p.color(i), strength=min(1.0, out * 2) * (1 - k / 4))


@effect("constellations", ["#cfe0ff", "#6f9bff"], fps=8, loop=24, scale=2)
def _constellations(p: Painter, t: float) -> None:
    """The Plough, Orion and Cassiopeia, drawn in one after another."""
    p.glow(0.25, 0.1, 1.0, 0.6, (30, 40, 110), 0.6)
    p.glow(0.8, 0.9, 1.0, 0.6, (60, 30, 100), 0.6)
    rng = random.Random(2)
    for _ in range(60):
        p.glow(rng.random(), rng.random(), 0.014, color=p.color(0),
               strength=0.45 + 0.25 * _wave(t, rng.randint(1, 5), rng.random()))
    figures = [
        ([(.02, .13), (.11, .06), (.18, .14), (.25, .23), (.27, .42), (.40, .44), (.42, .24)],
         [(0, 1), (1, 2), (2, 3), (3, 4), (4, 5), (5, 6), (6, 3)]),
        ([(.56, .30), (.68, .34), (.60, .58), (.625, .55), (.65, .52), (.55, .86), (.69, .83)],
         [(0, 1), (0, 2), (1, 4), (2, 3), (3, 4), (2, 5), (4, 6), (5, 6)]),
        ([(.78, .10), (.83, .27), (.885, .12), (.93, .29), (.985, .16)],
         [(0, 1), (1, 2), (2, 3), (3, 4)]),
    ]
    for i, (stars, lines) in enumerate(figures):
        at = (t - i / len(figures)) % 1.0
        drawn = min(1.0, at / 0.15)
        glow = _ease(at / 0.05) * (1 - _ease((at - 0.42) / 0.15))
        for k, (a, b) in enumerate(lines):
            along = max(0.0, min(1.0, drawn * len(lines) - k))
            (x0, y0), (x1, y1) = stars[a], stars[b]
            steps = 14
            for s in range(round(steps * along) + 1):
                m = s / steps
                p.glow(x0 + (x1 - x0) * m, y0 + (y1 - y0) * m, 0.014, color=p.color(1),
                       strength=0.7 * glow)
        for x, y in stars:
            p.glow(x, y, 0.035, color=p.color(0), strength=0.6 + 0.6 * glow)


@effect("viewfinder", ["#4dd8ff", "#ffffff"], loop=8, scale=2)
def _viewfinder(p: Painter, t: float) -> None:
    """A scan line sweeps across, and each key it passes snaps into focus."""
    w, h = p.image.size
    scale = 504 / w
    at = -0.15 + 1.5 * t
    row = []
    for x in range(w):
        behind = at - x / w
        row.append(round(255 * (math.exp(-behind / 0.09) if behind >= 0 else math.exp(behind / 0.006))))
    p.light(_image("L", (w, 1), row).resize((w, h), Image.Resampling.NEAREST), p.color(0), 0.6)
    draw = ImageDraw.Draw(p.image)
    for i in range(15):
        left, top = (i % 5) * (KEY + KEY_GAP), (i // 5) * (KEY + KEY_GAP)
        since = at - (left + KEY / 2) / 504
        snap = _ease(since / 0.05)
        level = 0.22 + 0.78 * snap * math.exp(-max(0.0, since) / 0.3)
        inset = 5 + 7 * snap * math.exp(-max(0.0, since) / 0.35)
        color = tuple(round(level * c) for c in p.color(1))
        x0, y0 = (left + inset) / scale, (top + inset) / scale
        x1, y1 = (left + KEY - inset) / scale, (top + KEY - inset) / scale
        for x, dx in ((x0, 6), (x1, -6)):
            for y, dy in ((y0, 6), (y1, -6)):
                draw.line((x, y, x + dx, y), fill=color)
                draw.line((x, y, x, y + dy), fill=color)


# ─── weather ──────────────────────────────────────────────────────────────


@effect("rain", ["#9fc4e8"], fps=20, loop=8, scale=2)
def _rain(p: Painter, t: float) -> None:
    """Rain from low cloud."""
    for i in range(5):
        p.glow(i / 4 + 0.05 * _wave(t, 1, i * 0.3), 0.0, 0.5, 0.35, (84, 100, 132), 0.8)
    p.glow(0.5, 1.1, 1.4, 0.4, (24, 62, 110), 0.9)
    rng = random.Random(6)
    for _ in range(75):
        x, start, laps, near = rng.random() * 1.1, rng.random(), rng.randint(5, 9), rng.uniform(.4, 1)
        fall = (t * laps + start) % 1.0
        p.glow(x - 0.05 * fall, -0.15 + 1.3 * fall, 0.012, 0.13 * near, p.color(0), 1.6 * near)


@effect("snow", ["#ffffff", "#cfe2ff"], loop=20, scale=2)
def _snow(p: Painter, t: float) -> None:
    """Big slow flakes."""
    p.glow(0.5, 0.0, 1.5, 0.7, (40, 52, 90), 0.8)
    p.glow(0.5, 1.15, 1.6, 0.4, (90, 110, 150), 0.8)
    rng = random.Random(8)
    for i in range(70):
        x, start, size = rng.random(), rng.random(), rng.uniform(0.02, 0.045)
        fall = (t * (1 + (size > 0.032)) + start) % 1.0
        p.glow(x + 0.025 * _wave(t, rng.randint(1, 3), start), -0.08 + 1.16 * fall, size,
               color=p.color(i), strength=1.3)


@effect("sunny", ["#ffd257", "#ff7a3c", "#e0459a", "#2766d8"], fps=30, loop=15, scale=2)
def _sunny(p: Painter, t: float) -> None:
    """Long beams reaching over the whole deck from the weather key's corner,
    turning from gold to coral to magenta on the way out."""
    size = p.image.size
    cx, cy = 36 / 504, 30 / 288
    p.glow(1.0, 0.9, 1.7, 1.2, p.color(3), 0.45)
    far = _distance_map(size, cx, cy)
    # Only a quarter turn is on the deck, so three arms give it finer steps.
    angle = _angle_map(size, cx, cy, 3)
    # Two sheets of beams sliding over each other never look the same twice.
    # Whole numbers of waves and turns keep the loop seamless.
    for waves, reach in (
        (((2, 1, .1), (5, -2, .4), (9, 1, .7)), 1.25),
        (((3, -1, .8), (7, 2, .2), (13, -1, .5)), 0.85),
    ):
        beams = []
        for v in range(256):
            x = sum(math.cos(math.tau * (n * v / 256 - turns * t + at)) for n, turns, at in waves)
            beams.append(round(255 * max(0.0, min(1.0, 0.5 + 0.42 * x)) ** 1.8))
        # The map has only 256 steps; the blur hides their edges.
        sheet = angle.point(beams).filter(ImageFilter.GaussianBlur(1.5))
        for k, (start, end) in enumerate(((-0.1, 0.42), (0.18, 0.75), (0.42, 1.2))):
            band = []
            for v in range(256):
                d = v / 255
                # A slow swell travels outwards, so the light seems to reach.
                swell = 0.8 + 0.2 * math.cos(math.tau * (2.5 * d - 3 * t))
                band.append(round(255 * swell * _ease((d - start) / 0.25) * _ease((end * reach - d) / 0.35)))
            p.light(ImageChops.multiply(sheet, far.point(band)), p.color(k), 0.5)
    p.glow(cx, cy, 0.42 + 0.03 * _wave(t, 3), color=p.color(0), strength=0.55)


@effect("moon", ["#dfe8ff", "#8fa8ff", "#5a4fc0", "#ffe9c4"], loop=24, scale=2)
def _moon(p: Painter, t: float) -> None:
    """Moonlight from the weather key's corner: a halo that slowly breathes, thin
    cloud lit up as it passes, stars further out and one shooting star a loop."""
    size = p.image.size
    cx, cy = 36 / 504, 30 / 288
    p.glow(0.25, 0.1, 1.7, 1.2, (30, 44, 120), 0.8)
    p.glow(1.0, 1.0, 1.3, 0.9, p.color(2), 0.4)
    rng = random.Random(21)
    for i in range(60):
        x, y, star = rng.random(), rng.random(), rng.uniform(0.018, 0.042)
        twinkle = _wave(t, rng.randint(2, 6), rng.random())
        # The moon outshines the ones near it.
        away = _ease((math.hypot(x - cx, (y - cy) * 288 / 504) - 0.2) / 0.35)
        p.glow(x, y, star, color=p.color(3 if i % 5 == 0 else 0),
               strength=away * (0.95 + 0.5 * twinkle))
    # The ring ice crystals make around a real moon, and a fainter one outside it.
    far = _distance_map(size, cx, cy)
    breath = _wave(t, 2)
    for radius, width, color, strength in ((0.27, 0.05, 0, 0.42), (0.5, 0.09, 1, 0.2)):
        at = radius + 0.012 * breath
        ring = [round(255 * math.exp(-((v / 255 - at) / width) ** 2)) for v in range(256)]
        p.light(far.point(ring), p.color(color), strength * (1 + 0.2 * breath))
    p.glow(cx, cy, 0.7, color=p.color(1), strength=0.34 + 0.04 * breath)
    p.glow(cx, cy, 0.3, color=p.color(0), strength=0.4)
    for i in range(4):
        x = ((t + i / 4 + rng.uniform(-0.05, 0.05)) % 1.0) * 1.9 - 0.45
        y = 0.16 + 0.24 * i
        for _ in range(5):
            wx = x + rng.uniform(-0.16, 0.16)
            lit = max(0.0, 1 - math.hypot(wx - cx, (y - cy) * 288 / 504) / 0.7)
            p.glow(wx, y + rng.uniform(-0.03, 0.03), rng.uniform(0.25, 0.45),
                   rng.uniform(0.05, 0.1), p.color(1), 0.07 + 0.17 * lit)
    since = (t - 0.55) * 24
    if 0 <= since < 1.1:
        for k in range(26):
            # The tail follows the head and thins out behind it.
            along = since / 1.1 - k * 0.011
            if along > 0:
                p.glow(0.98 - 0.6 * along, 0.08 + 0.72 * along, 0.035 - 0.0009 * k,
                       color=p.color(0), strength=1.7 * (1 - k / 26) * (1 - _ease((since - 0.7) / 0.4)))


@effect("clouds", ["#8fa3c4", "#5f7196"], loop=30)
def _clouds(p: Painter, t: float) -> None:
    """Banks of cloud drifting by at different heights."""
    p.glow(0.5, 0.0, 1.8, 0.9, (30, 48, 92), 0.9)
    rng = random.Random(12)
    for i in range(9):
        layer = i % 3
        x = ((t * (1 + (layer == 2)) + rng.random()) % 1.0) * 1.8 - 0.4
        y = 0.12 + 0.34 * layer + rng.uniform(-0.08, 0.08)
        for _ in range(6):
            p.glow(x + rng.uniform(-0.13, 0.13), y + rng.uniform(-0.05, 0.07),
                   rng.uniform(0.2, 0.36), color=p.color(layer), strength=(0.2, 0.22, 0.14)[layer])


@effect("storm", ["#9fc4e8", "#e6e9ff"], fps=20, loop=10, scale=2)
def _storm(p: Painter, t: float) -> None:
    """Rain with the odd flash of lightning."""
    _rain(p, t)
    for at, x in ((0.18, 0.7), (0.62, 0.25)):
        since = (t - at) * 10
        if 0 <= since < 0.7:
            # A double flicker, then an afterglow.
            flash = max(math.exp(-since / 0.05), 0.8 * math.exp(-abs(since - 0.16) / 0.05),
                        0.35 * math.exp(-since / 0.25))
            p.glow(x, 0.0, 1.5, 1.3, (120, 130, 200), flash)
            if since < 0.25:
                rng, y = random.Random(at), 0.0
                while y < 0.95:
                    p.glow(x, y, 0.022, color=p.color(1), strength=1.6 * flash)
                    x, y = x + rng.uniform(-0.011, 0.011), y + 0.02


# ─── reads the keys ───────────────────────────────────────────────────────


@effect("glow", ["#3a425c"], fps=10, loop=8, follows="keys")
def _glow_keys(p: Painter, t: float) -> None:
    """Each key glows in its own icon's colour, breathing in a slow diagonal
    wave. White icons get the effect's own, fainter colour. A glow must stay on
    its own key: the backdrop doesn't repaint the others when one changes."""
    for i, color in enumerate(p.scene.keys):
        if color is None:
            continue
        col, row = i % 5, i // 5
        breath = 0.5 + 0.5 * _wave(t, 1, -(col + row) / 7)
        p.glow((col * 108 + 36) / 504, (row * 108 + 36) / 288, 0.25,
               color=color or p.color(0), strength=0.35 + 0.75 * breath)


# ─── WoW ──────────────────────────────────────────────────────────────────


@lru_cache(maxsize=64)
def _words(text: str, size: int, color: Color) -> Image.Image:
    path = _font_path("DejaVu Sans:bold")
    font = ImageFont.truetype(path, size) if path else ImageFont.load_default()
    box = font.getbbox(text, stroke_width=2)
    out = Image.new("RGBA", (int(box[2] - box[0]) + 2, int(box[3] - box[1]) + 2))
    ImageDraw.Draw(out).text((1 - box[0], 1 - box[1]), text, font=font, fill=color,
                             stroke_width=2, stroke_fill=(0, 0, 0))
    return out


@effect("crits", ["#ffffff", "#ffd21f", "#3dff5a", "#c07bff", "#ff5a3c"], fps=20, loop=12, scale=1)
def _crits(p: Painter, t: float) -> None:
    """Floating combat text: hits, big yellow crits, heals and the odd DKP penalty."""
    p.glow(0.5, 1.1, 1.4, 0.5, (90, 24, 12), 0.6)
    rng = random.Random(40)
    odd = ["Dodge", "Miss", "Parry", "-50 DKP", "LEEROY!", "Resist", "Mrgl!"]
    for i in range(44):
        kind, at, key = rng.random(), rng.random(), rng.randrange(15)
        side, lift = rng.choice((-1, 1)), rng.uniform(-8, 8)
        since = ((t - at) % 1.0) * 12
        if i < len(odd):
            text, size, color, crit = odd[i], 15, p.color(0 if i % 3 else 4), i in (3, 4)
        elif kind < .45:
            text, size, color, crit = str(rng.randint(80, 999)), 15, p.color(0), False
        elif kind < .75:
            text, size, color, crit = str(rng.randint(1100, 9999)), 21, p.color(1), True
        elif kind < .9:
            text, size, color, crit = f"+{rng.randint(200, 1900)}", 15, p.color(2), False
        else:
            text, size, color, crit = str(rng.randint(300, 1500)), 16, p.color(3), False
        life = 1.7 if crit else 1.3
        if since > life:
            continue
        zoom = 1 + 0.9 * math.exp(-since / 0.07) if crit else 0.6 + 0.4 * _ease(since / 0.12)
        fade = 1 - _ease((since - life * 0.6) / (life * 0.4))
        x = (key % 5) * 108 + 36 + side * 16
        y = (key // 5) * 108 + 50 + lift - (34 if crit else 62) * _ease(since / life)
        p.stamp(_words(text, size, color), x, y, zoom, fade)


@lru_cache(maxsize=16)
def _coin(turn: int) -> Image.Image:
    """One of 16 positions of a spinning gold coin."""
    big = Image.new("RGBA", (72, 72))
    draw = ImageDraw.Draw(big)
    half = max(5, abs(math.cos(math.pi * turn / 16)) * 32)
    draw.ellipse((36 - half, 4, 36 + half, 68), fill=(150, 92, 12))
    inner = max(2, half - 6)
    draw.ellipse((36 - inner, 9, 36 + inner, 63), fill=(255, 205, 60))
    if inner > 12:
        draw.ellipse((36 - inner * .55, 20, 36 + inner * .55, 52), fill=(222, 156, 30))
        draw.line((36 - inner * .5, 18, 36 - inner * .75, 34), fill=(255, 246, 200), width=5)
    return big.resize((18, 18), Image.Resampling.LANCZOS)


_MURLOC = """
......FF.........
....FFFF.F.......
...FFGGGGFF......
..FFGGGGGGGG.....
.FFGGGGGGWWGG....
.FGGGGGGGWKKGG...
FFGGGGGGGWKKGGG..
.FGGGGGGGGGGGGGG.
.GGGGGGGDDDDDDDD.
.GGGGGGDTDTDTDT..
..GGGLLLDDDDDG...
..DGGLLLLGGGAA...
...DGGLLLGG.AAA..
""", ("....DDD..DD......\n...AAA...AAA.....", "....DD...DDD.....\n.....AAA..AA.....",
      "......DDDD.......\n......AAAAA......", ".....DD.DDD......\n...AAA...AA......")


@lru_cache(maxsize=16)
def _murloc(step: int, skin: Color) -> Image.Image:
    body, legs = _MURLOC
    rows = (body.strip("\n") + "\n" + legs[step]).split("\n")
    dark, light = (tuple(round(c * k) for c in skin) for k in (0.55, 1.0))
    colors = {"G": light, "D": dark, "F": (255, 120, 60), "W": (255, 240, 150), "K": (20, 10, 10),
              "T": (255, 255, 255), "L": (205, 225, 170), "A": (235, 160, 70)}
    out = Image.new("RGBA", (max(map(len, rows)), len(rows)))
    for y, row in enumerate(rows):
        for x, c in enumerate(row):
            if c in colors:
                out.putpixel((x, y), (*colors[c], 255))
    return out.resize((out.width * 3, out.height * 3), Image.Resampling.NEAREST)


def _dash(p: Painter, row: int, across: float, seconds: float, color: Color,
          says: str = "", back: bool = False) -> None:
    """A murloc hopping along a row. `across` runs 0 → 1, `seconds` moves its legs."""
    if not 0 <= across <= 1:
        return
    x = -40 + 584 * (1 - across if back else across)
    y = row * 108 + 44 - 7 * abs(math.sin(seconds * 11))
    sprite = _murloc(int(seconds * 14) % 4, color)
    p.stamp(ImageOps.mirror(sprite) if back else sprite, x, y)
    if says:
        p.stamp(_words(says, 12, (255, 235, 130)), x, y - 32)


@effect("loot", ["#1eff00", "#0070dd", "#a335ee", "#ff8000"], fps=20, loop=14, scale=1)
def _loot(p: Painter, t: float) -> None:
    """Gold rains down, loot beams go up in uncommon, rare, epic and legendary
    colours, and a murloc legs it with the lot."""
    drops = [(0, .02, 0), (3, .16, 1), (1, .30, 0), (4, .42, 2), (2, .58, 3), (0, .74, 1), (3, .86, 0)]
    for col, at, rarity in drops:
        since = ((t - at) % 1.0) * 14
        life = (2.2, 2.6, 3.2, 4.2)[rarity]
        if since > life:
            continue
        x, color = (col * 108 + 36) / 504, p.color(rarity)
        glow = _ease(since / 0.25) * (1 - _ease((since - life + 0.9) / 0.9))
        shimmer = 0.85 + 0.15 * math.sin(since * 9)
        width = 0.055 + 0.03 * rarity
        p.glow(x, 0.5, width, 1.1 * _ease(since / 0.3), color, 0.9 * glow * shimmer)
        p.glow(x, 0.95, width * 2.4, 0.22, color, 0.8 * glow)
        rng = random.Random(col * 7 + rarity)
        for _ in range(6 + 5 * rarity):
            up = (since * rng.uniform(0.35, 0.7) + rng.random()) % 1.0
            p.glow(x + rng.uniform(-1, 1) * width * 0.9, 1.05 - up, 0.016, color=(255, 255, 255),
                   strength=glow * (1 - up))
    rng = random.Random(17)
    for i in range(30):
        x, laps, start, spin = rng.random(), rng.randint(2, 4), rng.random(), rng.randint(9, 16)
        fall = (t * laps + start) % 1.0
        p.stamp(_coin(int(t * spin * 16 + i * 5) % 16), x * 504, -20 + 330 * fall ** 1.25, 1.0, 0.95)
    since = ((t - 0.88) % 1.0) * 14
    _dash(p, 2, since / 2.6, since, (63, 198, 168), "Mrglgl!", back=True)


@effect("murlocs", ["#3fc6a8", "#5b9cf0", "#b07be8", "#8ad04f"], fps=20, loop=16, scale=1)
def _murlocs(p: Painter, t: float) -> None:
    """Murlocs dash across the deck, gurgling. Mrglglgl!"""
    p.glow(0.5, 1.1, 1.6, 0.7, (10, 70, 90), 0.9)
    p.glow(0.2, 0.0, 1.0, 0.5, (14, 40, 80), 0.7)
    rng = random.Random(23)
    for _ in range(26):
        x, start, laps = rng.random(), rng.random(), rng.randint(1, 3)
        up = (t * laps + start) % 1.0
        p.glow(x + 0.01 * _wave(t, 5, start), 1.05 - 1.1 * up, rng.uniform(.012, .026),
               color=(120, 210, 230), strength=0.7)
    # row, when it sets off, seconds to cross, right to left?, skin, what it says
    for row, at, takes, back, skin, says in (
        (2, .02, 4.2, False, 0, "Mrgl!"), (2, .06, 4.2, False, 3, ""), (0, .30, 3.4, True, 1, "Mrglglgl!"),
        (1, .52, 3.8, False, 2, ""), (1, .56, 3.8, False, 0, "Rwlrwl!"), (2, .78, 3.0, True, 1, "Aaaughibbrgubugbugrguburgle!"),
    ):
        since = ((t - at) % 1.0) * 16
        _dash(p, row, since / takes, since, p.color(skin), says, back)


# ─── press ripple ─────────────────────────────────────────────────────────

RIPPLE_FPS, RIPPLE_STEPS = 25, 11


@lru_cache(maxsize=RIPPLE_STEPS)
def ripple(step: int) -> Image.Image:
    """A faint ring leaving the middle of a pressed key and dying out just past
    its edges. "L", at half size, over the key and the eight around it."""
    side = (3 * KEY + 2 * KEY_GAP) // 2
    at = step / RIPPLE_STEPS
    radius, strength = 14 + 40 * _ease(at ** 0.7), 0.32 * (1 - at) ** 1.5
    return _distance_map((side, side), 0.5, 0.5).point([
        round(255 * strength * _bump(v / 255 * side - radius, 7)) for v in range(256)
    ])
