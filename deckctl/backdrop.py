"""Animated background behind the keys.

One picture spans the whole deck, gaps between keys included, and each key
shows its own window onto it. Only keys that `render_key` drew on plain black
let it through. Album art and lit-up keys (DND on, current workspace, …) stay
solid, so state still reads at a glance.

It is built to cost close to nothing:

- An effect is a short loop. Each key's finished JPEGs are kept, so after the
  first lap a frame is only a USB write.
- Frames are painted at quarter size and scaled up, which is also what makes
  them soft.
- A key whose picture didn't change isn't sent.
- With no effect, or while the deck is dimmed, the thread sleeps.

To add an effect, write a function here with `@effect("name")`. It gets a
`Painter` and `t`, which runs 0 → 1 over one loop, so anything built from whole
turns of `t` loops without a seam. To add a picture or GIF, drop it in
`~/.config/deckctl/backgrounds/` and use its file name.
"""

from __future__ import annotations

import logging
import math
import random
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Callable

from PIL import Image, ImageChops, ImageColor, ImageFilter, ImageOps, ImageSequence

from .config import BackgroundConfig

log = logging.getLogger(__name__)

# Space between keys, in key pixels, so shapes cross the gaps in a straight line.
KEY_GAP = 36
# Effects paint at 1/SCALE of full size.
SCALE = 4
# Cached JPEGs are the main memory cost: about 2 KB × 15 keys × frames.
MAX_FRAMES = 450
FILE_FPS = 15
JPEG_QUALITY = 90
IMAGE_SUFFIXES = (".gif", ".webp", ".png", ".jpg", ".jpeg")

Color = tuple[int, int, int]


# ─── effects ──────────────────────────────────────────────────────────────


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

    def __init__(self, size: tuple[int, int], colors: list[Color]):
        self.image = Image.new("RGB", size)
        self.colors = colors

    def color(self, i: int) -> Color:
        return self.colors[i % len(self.colors)]

    def glow(self, x: float, y: float, rx: float, ry: float | None = None,
             color: Color = (255, 255, 255), strength: float = 1.0) -> None:
        """Add a soft blob at (x, y). Radii are in units of the deck's height."""
        w, h = self.image.size
        sprite = _glow(round(rx * h), round((ry or rx) * h), color)
        # Land between pixels. One pixel here is SCALE on the deck, so snapping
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
        part = _dim(part, strength)
        self.image.paste(ImageChops.add(self.image.crop(box), part), box)


def _dim(image: Image.Image, level: float) -> Image.Image:
    return image.point([min(255, round(v * level)) for v in range(256)] * 3)


EffectFn = Callable[[Painter, float], None]
# name → function, default colors, frames per second
EFFECTS: dict[str, tuple[EffectFn, list[Color], float]] = {}


def effect(name: str, colors: list[str], fps: float = 15):
    """Register an effect. Things that move need about 15 fps to look smooth;
    ones that only fade in place get by on 5."""
    def deco(fn: EffectFn) -> EffectFn:
        EFFECTS[name] = (fn, [_rgb(c) for c in colors], fps)
        return fn
    return deco


def _rgb(color: str) -> Color:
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


# ─── frames ───────────────────────────────────────────────────────────────


class _EffectFrames:
    def __init__(self, name: str, size: tuple[int, int], cfg: BackgroundConfig):
        self._fn, default, fps = EFFECTS[name]
        self._colors = [_rgb(c) for c in cfg.colors] or default
        self._size = (size[0] // SCALE, size[1] // SCALE)
        self._level = cfg.brightness
        # A loop too long for the cache runs at fewer fps, not at a faster pace.
        self.count = max(1, min(MAX_FRAMES, round((cfg.fps or fps) * cfg.loop_seconds)))
        self.fps = self.count / cfg.loop_seconds
        self._painted: dict[int, Image.Image] = {}

    def paint(self, i: int) -> Image.Image:
        if i not in self._painted:
            painter = Painter(self._size, self._colors)
            self._fn(painter, i / self.count)
            self._painted[i] = _dim(painter.image, self._level)
        return self._painted[i]


class _FileFrames:
    """A picture or animation, cropped to fill the deck, at its own speed."""

    def __init__(self, path: Path, size: tuple[int, int], cfg: BackgroundConfig):
        half = (size[0] // 2, size[1] // 2)
        self.fps = cfg.fps or FILE_FPS
        self._frames: list[Image.Image] = []
        now = 0.0
        with Image.open(path) as src:
            still = getattr(src, "n_frames", 1) == 1
            for frame in ImageSequence.Iterator(src):
                now += frame.info.get("duration", 0) / 1000 or 0.1
                # Repeat it for as long as it shows; skip it if that's too short.
                copies = 1 if still else math.ceil(now * self.fps - 1e-6) - len(self._frames)
                if copies <= 0:
                    continue
                fitted = _dim(ImageOps.fit(frame.convert("RGB"), half), cfg.brightness)
                self._frames += [fitted] * copies
                if len(self._frames) >= MAX_FRAMES:
                    log.info("background: %s is long; using the first %.0f s",
                             path.name, MAX_FRAMES / self.fps)
                    del self._frames[MAX_FRAMES:]
                    break
        self.count = len(self._frames)

    def paint(self, i: int) -> Image.Image:
        return self._frames[i]


def find_image(config_dir: Path, name: str) -> Path | None:
    folder = config_dir / "backgrounds"
    # Only names, so nothing outside the folder can be asked for.
    name = Path(name).name
    for candidate in (folder / name, *(folder / (name + s) for s in IMAGE_SUFFIXES)):
        if candidate.is_file():
            return candidate
    return None


# ─── the backdrop ─────────────────────────────────────────────────────────


class Backdrop:
    """Sits between the pages and the deck, and puts the background in.

    Everything that draws a key goes through `set_key_image`, so a key redrawn
    by a widget keeps its background and can't be overwritten by a stale frame.
    """

    def __init__(self, deck, cfg: BackgroundConfig, config_dir: Path,
                 paused: Callable[[], bool] = lambda: False,
                 override: str | None = None):
        self._deck = deck
        self._cfg = cfg
        self._config_dir = config_dir
        self._paused = paused
        # Picked on the deck; beats the page and the config until dropped.
        self.override = override
        self._page_background: str | None = None
        w, h = deck.key_size
        self._size = (deck.cols * (w + KEY_GAP) - KEY_GAP,
                      deck.rows * (h + KEY_GAP) - KEY_GAP)
        # Guards everything below, and is held while a key is written so the
        # last image a widget drew always wins.
        self._lock = threading.Lock()
        self._name = "none"
        self._frames: _EffectFrames | _FileFrames | None = None
        self._i = 0
        self._keys: dict[int, tuple[Image.Image | None, Image.Image | None]] = {}
        self._encoded: dict[int, dict[int, bytes]] = {}
        self._sent: dict[int, bytes] = {}
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._subs: list[Callable[[], None]] = []

    def show(self, page_background: str | None) -> None:
        """Switch to a page's background, or the default one if it sets none."""
        with self._lock:
            self._page_background = page_background
            name = self.override or page_background or self._cfg.effect
            if name == self._name:
                return
            self._name = name
            self._frames = self._load(name)
            self._encoded.clear()
            self._i = 0
            animated = self._frames is not None and self._frames.count > 1
        if not animated:
            self._wake.clear()
            return
        self._wake.set()
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="backdrop", daemon=True)
            self._thread.start()

    @property
    def name(self) -> str:
        """What is showing now."""
        return self._name

    def choices(self) -> list[str]:
        folder = self._config_dir / "backgrounds"
        files = sorted(p.name for p in folder.iterdir()
                       if p.suffix.lower() in IMAGE_SUFFIXES) if folder.is_dir() else []
        return [*EFFECTS, *files, "none"]

    def knows(self, name: str) -> bool:
        return (name == "none" or name in EFFECTS
                or find_image(self._config_dir, name) is not None)

    def subscribe(self, cb: Callable[[], None]) -> Callable[[], None]:
        """Call `cb` whenever `use` or `next` changes the background."""
        self._subs.append(cb)
        return lambda: self._subs.remove(cb) if cb in self._subs else None

    def next(self) -> None:
        """Switch to the choice after the current one."""
        choices = self.choices()
        # The config may name a file without its suffix.
        at = next((i for i, c in enumerate(choices)
                   if self._name in (c, Path(c).stem)), -1)
        self.use(choices[(at + 1) % len(choices)])

    def use(self, name: str | None) -> None:
        """Show `name` on every page for now; None goes back to the config."""
        self.override = name
        self.show(self._page_background)
        for idx in range(self._deck.key_count):
            with self._lock:
                if idx in self._keys:
                    self._draw(idx, self._keys[idx][0])
        for cb in list(self._subs):
            cb()

    def _load(self, name: str) -> _EffectFrames | _FileFrames | None:
        if name == "none":
            return None
        try:
            if name in EFFECTS:
                return _EffectFrames(name, self._size, self._cfg)
            path = find_image(self._config_dir, name)
            if path is not None:
                return _FileFrames(path, self._size, self._cfg)
            log.warning("background: no effect or image named %r (effects: %s)",
                        name, ", ".join(sorted(EFFECTS)))
        except Exception:
            log.exception("background: could not load %r", name)
        return None

    def set_key_image(self, idx: int, image: Image.Image | None) -> None:
        with self._lock:
            self._draw(idx, image)

    def _draw(self, idx: int, image: Image.Image | None) -> None:
        """Take a key's new image and write it. Needs the lock."""
        mask = None if image is None else image.info.get("backdrop")
        if mask is not None and self._frames is not None:
            # Grow and blur the icon and text a little, so they sit in a
            # soft dark patch instead of straight on the colours.
            halo = mask.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.GaussianBlur(2))
            mask = ImageOps.invert(ImageChops.lighter(mask, halo))
        self._keys[idx] = (image, mask)
        self._encoded.pop(idx, None)
        self._sent.pop(idx, None)
        if self._frames is not None and (image is None or mask is not None):
            self._send(idx)
        else:
            self._deck.set_key_image(idx, image)

    def _send(self, idx: int) -> None:
        """Write one see-through key at the current frame. Needs the lock."""
        cache = self._encoded.setdefault(idx, {})
        native = cache.get(self._i)
        if native is None:
            native = cache[self._i] = self._deck.encode_key(self._compose(idx), JPEG_QUALITY)
        if native != self._sent.get(idx):
            self._sent[idx] = native
            self._deck.write_key(idx, native)

    def _compose(self, idx: int) -> Image.Image:
        assert self._frames is not None
        picture = self._frames.paint(self._i)
        w, h = self._deck.key_size
        row, col = divmod(idx, self._deck.cols)
        sx, sy = picture.width / self._size[0], picture.height / self._size[1]
        x, y = col * (w + KEY_GAP), row * (h + KEY_GAP)
        window = picture.resize((w, h), Image.Resampling.BILINEAR,
                                box=(x * sx, y * sy, (x + w) * sx, (y + h) * sy))
        image, mask = self._keys[idx]
        if image is None:
            return window
        assert mask is not None
        behind = Image.composite(window, Image.new("RGB", (w, h)), mask)
        return ImageChops.add(image, behind)

    def tick(self) -> None:
        """Advance one frame and send the keys that changed."""
        with self._lock:
            if self._frames is None:
                return
            self._i = (self._i + 1) % self._frames.count
        # The lock is dropped between keys so a widget redraw never waits for
        # more than one of them.
        for idx in range(self._deck.key_count):
            with self._lock:
                if self._frames is None or self._stopped.is_set():
                    return
                image, mask = self._keys.get(idx, (None, None))
                if idx in self._keys and (image is None or mask is not None):
                    self._send(idx)

    def _loop(self) -> None:
        due = time.monotonic()
        while not self._stopped.is_set():
            self._wake.wait()
            frames = self._frames
            period = 1 / frames.fps if frames is not None else 0.5
            # Keep to the beat however long the last frame took, but always
            # leave a gap, and don't rush to catch up after a pause.
            now = time.monotonic()
            due = max(due + period, now + period / 4)
            if self._stopped.wait(due - now):
                return
            if self._paused() or not self._deck.connected:
                self._stopped.wait(0.5)
                continue
            try:
                self.tick()
            except Exception:
                log.exception("background: stopped after an error")
                return

    def stop(self) -> None:
        """End the animation. Waits for a write in progress, so none come after."""
        self._stopped.set()
        self._wake.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
