"""`background` widget — switch the animated background while it runs.

Tap for the next one: each effect, then each file in `backgrounds/`, then
none. Hold to go back to what the config says. The choice covers every page
and is never saved: a reload or restart drops it.

Settings:
    icon          default: palette
    icon_scale    forwarded to render_key
"""

from __future__ import annotations

from pathlib import Path

from PIL.Image import Image

from ..render import render_key
from . import WidgetDeps, register


@register("background")
class BackgroundWidget:
    def __init__(self, settings: dict, deps: WidgetDeps):
        self.icon: str = settings.get("icon") or "palette"
        self.icon_scale = settings.get("icon_scale")
        self._deps = deps
        self.invalidate = None
        self._unsub = None
        if deps.backdrop is not None:
            self._unsub = deps.backdrop.subscribe(self._on_change)

    def render(self) -> Image:
        backdrop = self._deps.backdrop
        name = Path(backdrop.name).stem if backdrop is not None else "none"
        return render_key(
            size=self._deps.key_size,
            icons=self._deps.icons,
            icon=self.icon,
            label=name if len(name) <= 11 else name[:10] + "…",
            font_family=self._deps.font,
            icon_scale=self.icon_scale,
        )

    def on_press(self, ctx) -> None:
        if self._deps.backdrop is not None:
            self._deps.backdrop.next()

    def on_long_press(self, ctx) -> None:
        if self._deps.backdrop is not None:
            self._deps.backdrop.use(None)

    def _on_change(self) -> None:
        # Also fires for `deckctl background …` in a terminal.
        cb = self.invalidate
        if cb is not None:
            cb()

    def dispose(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        self.invalidate = None
