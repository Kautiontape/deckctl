"""Animated background behind the keys.

One picture spans the whole deck, gaps between keys included, and each key
shows its own window onto it. Only keys that `render_key` drew on plain black
let it through. Album art and lit-up keys (DND on, current workspace, …) stay
solid, so state still reads at a glance.

It is built to cost close to nothing:

- An effect is a short loop. Each key's finished JPEGs are kept, so after the
  first lap a frame is only a USB write.
- Soft effects are painted at quarter size and scaled up.
- They're also kept when the page changes, so coming back costs nothing.
- A key whose picture didn't change isn't sent.
- With no effect, or while the deck is dimmed, the thread sleeps.

The effects are in effects.py. To add a picture or GIF, drop it in
`~/.config/deckctl/backgrounds/` and use its file name.

Some backgrounds follow what the keys show. Widgets leave notes for them in
`image.info`: `playing` and `palette` (mpris), `weather` (weather).
"""

from __future__ import annotations

import hashlib
import logging
import math
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Callable

from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageSequence

from .config import BackgroundConfig
from .effects import (
    EFFECTS,
    KEY_GAP,
    RIPPLE_FPS,
    RIPPLE_STEPS,
    Painter,
    Scene,
    dim,
    rgb,
    ripple,
)
from .render import icon_color

log = logging.getLogger(__name__)

# Cached JPEGs are the main memory cost: about 2 KB × 15 keys × frames.
MAX_FRAMES = 450
CACHE_BYTES = 48 * 1024 * 1024
FILE_FPS = 15
JPEG_QUALITY = 90
IMAGE_SUFFIXES = (".gif", ".webp", ".png", ".jpg", ".jpeg")


# Whichever effect suits the last weather a `weather` key reported.
WEATHER = "weather"
RIPPLE_COLOR = (150, 185, 255)


def weather_effect(weather: tuple[int, bool] | None) -> str:
    """The effect for a WMO weather code and whether it's day."""
    if weather is None:
        return "stars"
    code, is_day = weather
    if code <= 1:
        return "sunny" if is_day else "moon"
    if code >= 95:
        return "storm"
    if 71 <= code <= 77 or code in (85, 86):
        return "snow"
    if code >= 51:
        return "rain"
    return "clouds"


# ─── frames ───────────────────────────────────────────────────────────────


class _EffectFrames:
    def __init__(self, name: str, size: tuple[int, int], cfg: BackgroundConfig):
        self.name = name
        self.follows = EFFECTS[name].follows
        self.scene = Scene()
        self._effect = EFFECTS[name]
        self._colors = [rgb(c) for c in cfg.colors]
        self._size = size
        self._level = cfg.brightness
        loop = cfg.loop_seconds or self._effect.loop
        # A loop too long for the cache runs at fewer fps, not at a faster pace.
        self.count = max(1, min(MAX_FRAMES, round((cfg.fps or self._effect.fps) * loop)))
        self.fps = self.count / loop
        # Only the latest: once every key has its JPEG, pictures aren't needed.
        self._last: tuple[int, Image.Image] | None = None

    def paint(self, i: int) -> Image.Image:
        if self._last is None or self._last[0] != i:
            colors = self._colors or list(self.scene.palette) or self._effect.colors
            painter = Painter(self._size, colors, self._effect.scale, self.scene)
            self._effect.paint(painter, i / self.count)
            self._last = i, dim(painter.image, self._level)
        return self._last[1]

    def look(self, scene: Scene) -> bool:
        """Paint for these keys from now on. True if that changes the picture."""
        if scene == self.scene:
            return False
        self.scene, self._last = scene, None
        return True


class _FileFrames:
    """A picture or animation, cropped to fill the deck, at its own speed."""

    follows = ""

    def __init__(self, path: Path, size: tuple[int, int], cfg: BackgroundConfig):
        self.name = path.name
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
                fitted = dim(ImageOps.fit(frame.convert("RGB"), half), cfg.brightness)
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
                 override: str | None = None,
                 weather: tuple[int, bool] | None = None):
        self._deck = deck
        self._cfg = cfg
        self._config_dir = config_dir
        self._paused = paused
        # Picked on the deck; beats the page and the config until dropped.
        self.override = override
        # The last (WMO code, is it day) seen on a key.
        self.weather = weather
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
        # JPEGs by frame, for each see-through key once it is drawn; a key that
        # isn't in here is left alone by the animation. They live on the shelf,
        # with those of earlier images, least recently used first.
        self._encoded: dict[int, dict[int, bytes]] = {}
        self._shelf: OrderedDict[tuple, dict[int, bytes]] = OrderedDict()
        self._shelf_bytes = 0
        # Pressed keys: when, and the ripple's colour.
        self._ripples: dict[int, tuple[float, tuple[int, int, int]]] = {}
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
            self._start()
            animated = self._frames is not None and self._frames.count > 1
        if not animated:
            self._wake.clear()
            return
        self._wake.set()
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="backdrop", daemon=True)
            self._thread.start()

    def _start(self) -> None:
        """Begin the current background from its first frame. Needs the lock."""
        name = self._name
        if name == WEATHER:
            name = weather_effect(self.weather)
            log.info("background: weather %s shows %s", self.weather or "not loaded yet", name)
        self._frames = self._load(name)
        self._encoded.clear()
        self._ripples.clear()
        self._i = 0

    @property
    def name(self) -> str:
        """What is showing now."""
        return self._name

    def choices(self) -> list[str]:
        folder = self._config_dir / "backgrounds"
        files = sorted(p.name for p in folder.iterdir()
                       if p.suffix.lower() in IMAGE_SUFFIXES) if folder.is_dir() else []
        return [*EFFECTS, WEATHER, *files, "none"]

    def knows(self, name: str) -> bool:
        return (name in ("none", WEATHER) or name in EFFECTS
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
        self._redraw()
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

    def draw_page(self, images: dict[int, Image.Image]) -> None:
        """Draw every key of a new page; ones not in `images` are unused."""
        with self._lock:
            self._ripples.clear()
            self._encoded.clear()
            # All of them first, so nothing is painted to suit the old page.
            self._keys = {i: (images.get(i), None) for i in range(self._deck.key_count)}
        self._redraw()

    def set_key_image(self, idx: int, image: Image.Image | None) -> None:
        with self._lock:
            self._keys[idx] = (image, None)
            self._encoded.pop(idx, None)
            all_change = self._look_at_keys()
            if not all_change:
                self._draw(idx)
        if all_change:
            self._redraw()

    def _redraw(self) -> None:
        with self._lock:
            self._look_at_keys()
        for idx in range(self._deck.key_count):
            with self._lock:
                if idx in self._keys:
                    self._draw(idx)

    def _look_at_keys(self) -> bool:
        """Pass on what the background needs to know about the keys. True if every
        key has to be redrawn for it. Needs the lock."""
        images = [self._keys.get(i, (None, None))[0] for i in range(self._deck.key_count)]
        notes = [im.info for im in images if im is not None]
        weather = next((n["weather"] for n in notes if "weather" in n), self.weather)
        if weather != self.weather:
            before, self.weather = weather_effect(self.weather), weather
            if self._name == WEATHER and weather_effect(weather) != before:
                self._start()
                return True
        if not isinstance(self._frames, _EffectFrames):
            return False
        if self._frames.follows == "music":
            # With no music key on the page, act as if it plays.
            music = next((n for n in notes if "playing" in n), {"playing": True})
            if self._frames.look(Scene(palette=music.get("palette", ()), playing=music["playing"])):
                self._encoded.clear()
                return True
        if self._frames.follows == "keys":
            self._frames.look(Scene(keys=tuple(
                None if im is None else icon_color(im) for im in images)))
        return False

    def _draw(self, idx: int) -> None:
        """Write a key whose image or background changed. Needs the lock."""
        image = self._keys[idx][0]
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
            self._encoded[idx] = self._from_shelf(idx)
            self._send(idx)
        else:
            self._deck.set_key_image(idx, image)

    def _from_shelf(self, idx: int) -> dict[int, bytes]:
        """The JPEGs made so far of a key as it looks now. Needs the lock."""
        assert self._frames is not None
        image, mask = self._keys[idx]
        pixels = b"" if image is None or mask is None else image.tobytes() + mask.tobytes()
        scene = getattr(self._frames, "scene", Scene())
        looks = (self._frames.name, scene.palette, scene.playing,
                 scene.keys[idx] if scene.keys else None,
                 idx, hashlib.blake2b(pixels, digest_size=16).digest())
        made = self._shelf.setdefault(looks, {})
        self._shelf.move_to_end(looks)
        return made

    def _send(self, idx: int) -> None:
        """Write one see-through key at the current frame. Needs the lock."""
        ring = self._ring(idx)
        if ring is not None:
            native = self._deck.encode_key(self._compose(idx, ring), JPEG_QUALITY)
        else:
            made = self._encoded[idx]
            native = made.get(self._i)
            if native is None:
                native = made[self._i] = self._deck.encode_key(self._compose(idx), JPEG_QUALITY)
                self._shelf_bytes += len(native)
                if self._shelf_bytes > CACHE_BYTES:
                    self._clear_shelf()
        if native != self._sent.get(idx):
            self._sent[idx] = native
            self._deck.write_key(idx, native)

    def _clear_shelf(self) -> None:
        """Throw out the longest unused JPEGs, but none that are showing."""
        showing = {id(made) for made in self._encoded.values()}
        for looks, made in list(self._shelf.items()):
            if self._shelf_bytes <= CACHE_BYTES:
                return
            if id(made) not in showing:
                del self._shelf[looks]
                self._shelf_bytes -= sum(map(len, made.values()))

    def _compose(self, idx: int, ring: Image.Image | None = None) -> Image.Image:
        assert self._frames is not None
        picture = self._frames.paint(self._i)
        w, h = self._deck.key_size
        row, col = divmod(idx, self._deck.cols)
        sx, sy = picture.width / self._size[0], picture.height / self._size[1]
        x, y = col * (w + KEY_GAP), row * (h + KEY_GAP)
        window = picture.resize((w, h), Image.Resampling.BILINEAR,
                                box=(x * sx, y * sy, (x + w) * sx, (y + h) * sy))
        if ring is not None:
            window = ImageChops.add(window, ring)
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
                if idx in self._encoded:
                    self._send(idx)

    # ─── press ripple ─────────────────────────────────────────────────────

    def ripple(self, idx: int) -> None:
        """Send a small ring out from a pressed key, behind the icons around it."""
        with self._lock:
            if self._frames is None or idx not in self._keys:
                return
            image = self._keys[idx][0]
            color = image is not None and "backdrop" in image.info and icon_color(image)
            running = bool(self._ripples)
            self._ripples[idx] = time.monotonic(), color or RIPPLE_COLOR
        if not running:
            threading.Thread(target=self._ripple_loop, name="ripple", daemon=True).start()

    def _ripple_loop(self) -> None:
        """Redraw the keys near a press until the last ring is gone."""
        touched: set[int] = set()
        while not self._stopped.is_set():
            with self._lock:
                now = time.monotonic()
                self._ripples = {k: r for k, r in self._ripples.items()
                                 if now - r[0] < RIPPLE_STEPS / RIPPLE_FPS}
                over = not self._ripples
                touched |= {k for pressed in self._ripples for k in self._around(pressed)}
            for idx in touched:
                with self._lock:
                    if idx in self._encoded and not self._stopped.is_set():
                        self._send(idx)
            if over or self._stopped.wait(1 / RIPPLE_FPS):
                return

    def _around(self, idx: int) -> list[int]:
        """A key and its neighbours."""
        cols, (row, col) = self._deck.cols, divmod(idx, self._deck.cols)
        return [r * cols + c
                for r in range(max(0, row - 1), min(self._deck.rows, row + 2))
                for c in range(max(0, col - 1), min(cols, col + 2))]

    def _ring(self, idx: int) -> Image.Image | None:
        """The rings crossing a key right now, or None. Needs the lock."""
        out = None
        for pressed, (since, color) in self._ripples.items():
            step = int((time.monotonic() - since) * RIPPLE_FPS)
            if step >= RIPPLE_STEPS or idx not in self._around(pressed):
                continue
            w, h = self._deck.key_size
            (row, col), (row0, col0) = divmod(idx, self._deck.cols), divmod(pressed, self._deck.cols)
            x, y = (col - col0 + 1) * (w + KEY_GAP) / 2, (row - row0 + 1) * (h + KEY_GAP) / 2
            part = ripple(step).resize((w, h), Image.Resampling.BILINEAR,
                                       box=(x, y, x + w / 2, y + h / 2))
            ring = Image.merge("RGB", [
                part.point([round(v * c / 255) for v in range(256)]) for c in color])
            out = ring if out is None else ImageChops.add(out, ring)
        return out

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
        with self._lock:
            self._encoded.clear()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
