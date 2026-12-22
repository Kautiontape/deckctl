"""deckctl daemon entrypoint."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from .actions import ActionContext
from .backdrop import Backdrop
from .config import DeckConfig, PageDef, load_deck_config, load_pages, load_secrets
from .deck import DeckHandle
from .pages import ActivePage, PageStack, make_widget_deps
from .services.bluez import BluezService
from .services.control import ControlService, run_background_command
from .services.ha import HAService
from .services.idle_inhibit import IdleInhibitService
from .services.marks import MarksService
from .services.mpris import MprisService, start_glib_loop
from .services.pipewire import PipewireService
from .services.producers import (
    AudioSinkProducer,
    AudioSourceProducer,
    BluezProducer,
    RecentsProducer,
)
from .services.recents import RecentsService
from .services.subsonic import SubsonicService
from .services.sway import SwayService
from .services.swaync import SwayncService
from .services.color_scheme import ColorSchemeService

log = logging.getLogger("deckctl")

# Presses this soon after a page is drawn are dropped, so a key bounce or a
# press made during the redraw can't act on a page that wasn't on screen yet.
PAGE_SETTLE_SECONDS = 0.2

# How long the watchdog waits between tries at reopening a missing deck.
RECONNECT_SECONDS = 3.0


class Daemon:
    def __init__(self, config_dir: Path):
        self.config_dir = config_dir
        self.deck: DeckHandle | None = None
        self.cfg: DeckConfig | None = None
        self.pages: dict[str, PageDef] = {}
        self.secrets: dict[str, str] = {}
        self.page_stack: PageStack | None = None
        self.active: ActivePage | None = None
        self.backdrop: Backdrop | None = None
        self.mpris: MprisService | None = None
        self.pipewire: PipewireService | None = None
        self.ha: HAService | None = None
        self.sway: SwayService | None = None
        self.marks: MarksService | None = None
        self.recents: RecentsService | None = None
        self.bluez: BluezService | None = None
        self.subsonic: SubsonicService | None = None
        self.swaync: SwayncService | None = None
        self.inhibit: IdleInhibitService | None = None
        self.color_scheme: ColorSchemeService | None = None
        self.control: ControlService | None = None
        self._stop = threading.Event()
        self._reload_lock = threading.Lock()
        # Idle-dim state.
        self._last_activity = 0.0
        self._dimmed = False
        self._dimmer_thread: threading.Thread | None = None
        # When the current page finished drawing; see PAGE_SETTLE_SECONDS.
        self._page_drawn_at = 0.0

    # ─── lifecycle ────────────────────────────────────────────────────────

    def start(self) -> None:
        import time
        self._load_config()
        assert self.cfg is not None
        self._last_activity = time.monotonic()
        # GLib + dbus must be set up before MprisService.
        start_glib_loop()
        try:
            self.mpris = MprisService()
        except Exception:
            log.exception("mpris init failed; mpris widgets will be inert")
            self.mpris = None
        try:
            self.pipewire = PipewireService()
        except Exception:
            log.exception("pipewire init failed; volume/mic widgets will be inert")
            self.pipewire = None
        self.ha = HAService(
            url=self.secrets.get("HA_URL"),
            token=self.secrets.get("HA_TOKEN"),
        )
        if not self.ha.configured:
            log.info("ha: secrets not set; ha_action keys will be no-ops")
        self.sway = SwayService()
        self.marks = MarksService(self.sway)
        self.recents = RecentsService(self.sway)
        try:
            self.bluez = BluezService()
        except Exception:
            log.exception("bluez init failed; bluetooth widgets will be inert")
            self.bluez = None
        try:
            self.swaync = SwayncService()
        except Exception:
            log.exception("swaync init failed; DND widget will be inert")
            self.swaync = None
        self.inhibit = IdleInhibitService()
        self.inhibit.restore()
        try:
            self.color_scheme = ColorSchemeService()
        except Exception:
            log.exception("color_scheme init failed; dark-mode widget will be inert")
            self.color_scheme = None
        self.subsonic = SubsonicService(
            url=self.secrets.get("SUBSONIC_URL"),
            credential=self.secrets.get("SUBSONIC_CRED"),
        )
        if not self.subsonic.configured:
            log.info(
                "subsonic: no credentials in secrets.env and Feishin storage "
                "didn't yield any either; star button will be inert",
            )
        try:
            self.control = ControlService(lambda: self.backdrop)
        except Exception:
            log.exception("control init failed; `deckctl background` won't work")
        try:
            self._open_deck()
        except Exception as e:
            # Not fatal: the watchdog keeps trying until the deck shows up.
            log.warning("deck: not available at startup (%s)", e)

        signal.signal(signal.SIGHUP, lambda *_: self.reload())
        signal.signal(signal.SIGTERM, lambda *_: self.stop())
        signal.signal(signal.SIGINT, lambda *_: self.stop())

        # Always spawn the dimmer thread; it consults cfg each loop and
        # stays alive across reloads, so toggling idle_dim_seconds via
        # SIGHUP works without a full restart.
        self._dimmer_thread = threading.Thread(
            target=self._dim_loop, name="idle-dimmer", daemon=True,
        )
        self._dimmer_thread.start()

        # Disconnect watchdog: reopens the deck whenever it goes away (a USB
        # reset on resume from suspend, a hub dropping out, an unplug).
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, name="deck-watchdog", daemon=True,
        )
        self._watchdog_thread.start()

        log.info("running. Ctrl-C to stop.")
        self._stop.wait()
        self._shutdown()

    def _watchdog_loop(self) -> None:
        """Notice when the deck is gone and bring it back.

        Checks once a second. While there is no usable deck it retries
        every RECONNECT_SECONDS for as long as it takes: after a resume or
        a hub glitch the deck can be missing for well over a minute, and
        exiting instead ran into systemd's start limit, which left the
        service dead until someone restarted it by hand.
        """
        while not self._stop.is_set():
            self._stop.wait(1.0)
            if self._stop.is_set():
                return
            deck = self.deck
            if deck is not None and deck.check():
                continue

            log.warning("deck: not connected, waiting for it")
            attempt = 0
            while not self._stop.is_set():
                self._stop.wait(RECONNECT_SECONDS)
                if self._stop.is_set():
                    return
                attempt += 1
                try:
                    self._open_deck()
                except Exception as e:
                    # The first few, then about once a minute.
                    if attempt <= 3 or attempt % 20 == 0:
                        log.warning("deck: reconnect attempt %d failed: %s", attempt, e)
                    continue
                log.info("deck: reconnected after attempt %d", attempt)
                break

    def _open_deck(self) -> None:
        """Close any old handle, open a fresh one, draw the default page."""
        import time
        old = self.deck
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
        assert self.cfg is not None
        deck = DeckHandle(serial=self.cfg.serial)
        deck.set_brightness(self.cfg.brightness)
        deck.set_key_callback(self._on_key)
        self.deck = deck
        # The deck is at full brightness again, so restart the idle timer.
        self._dimmed = False
        self._last_activity = time.monotonic()
        # Rebuild widget deps with the new key_size (in case it differs)
        # and draw the page so the deck shows the right thing.
        self._build_active_page()

    def _dim_loop(self) -> None:
        """Drop brightness when idle for `idle_dim_seconds`. Wakes on key press.

        Re-reads `self.cfg` each iteration so SIGHUP reloads take effect
        without restarting the thread. Stays alive across enable/disable.
        """
        import time
        last_logged = None
        while not self._stop.is_set():
            cfg = self.cfg
            if cfg is None:
                self._stop.wait(1.0)
                continue
            if cfg.idle_dim_seconds <= 0:
                # Disabled. Restore brightness if we were dimmed.
                if self._dimmed and self.deck is not None:
                    try:
                        self.deck.set_brightness(cfg.brightness)
                        self._dimmed = False
                        log.info("auto-dim: disabled via reload, restored")
                    except Exception:
                        log.exception("auto-dim restore on disable failed")
                last_logged = None
                self._stop.wait(2.0)
                continue
            cur = (cfg.idle_dim_seconds, cfg.idle_dim_brightness)
            if cur != last_logged:
                log.info("auto-dim active: %ds idle → brightness %d%%", *cur)
                last_logged = cur
            elapsed = time.monotonic() - self._last_activity
            if not self._dimmed and elapsed >= cfg.idle_dim_seconds:
                if self.deck is not None:
                    try:
                        self.deck.set_brightness(cfg.idle_dim_brightness)
                        self._dimmed = True
                        log.info("auto-dim: dimmed (idle %.1fs)", elapsed)
                    except Exception:
                        log.exception("idle dim failed")
            self._stop.wait(1.0)

    def stop(self) -> None:
        self._stop.set()

    def reload(self) -> None:
        with self._reload_lock:
            log.info("reloading config")
            if self.backdrop is not None:
                self.backdrop.override = None
            try:
                self._load_config()
                if self.deck is not None:
                    self._build_active_page()
            except Exception:
                log.exception("reload failed")

    def _shutdown(self) -> None:
        log.info("shutting down")
        if self.active is not None:
            self.active.dispose()
            self.active = None
        if self.inhibit is not None:
            # Don't leak the systemd-inhibit subprocess on exit.
            self.inhibit.shutdown()
        if self.backdrop is not None:
            self.backdrop.stop()
        if self.deck is not None:
            self.deck.close()

    # ─── internals ────────────────────────────────────────────────────────

    def _load_config(self) -> None:
        deck_path = self.config_dir / "deck.toml"
        if not deck_path.exists():
            raise FileNotFoundError(f"missing {deck_path}")
        self.cfg = load_deck_config(deck_path)
        self.pages = load_pages(self.config_dir / "pages")
        self.secrets = load_secrets(self.cfg.secrets_path)
        log.info("loaded %d page(s): %s", len(self.pages), sorted(self.pages))

    def _build_active_page(self) -> None:
        assert self.deck is not None and self.cfg is not None
        deps = make_widget_deps(self.cfg, self.deck.key_size)
        deps.mpris = self.mpris
        deps.pipewire = self.pipewire
        deps.ha = self.ha
        deps.marks = self.marks
        deps.bluez = self.bluez
        deps.subsonic = self.subsonic
        deps.sway = self.sway
        deps.swaync = self.swaync
        deps.inhibit = self.inhibit
        deps.color_scheme = self.color_scheme
        producers: dict[str, object] = {}
        if self.pipewire is not None:
            producers["audio_sink"] = AudioSinkProducer(self.pipewire)
            producers["audio_source"] = AudioSourceProducer(self.pipewire)
        if self.bluez is not None:
            producers["bluez"] = BluezProducer(self.bluez)
        if self.recents is not None:
            producers["recents"] = RecentsProducer(self.recents)
        deps.producers = producers  # type: ignore[assignment]

        # A background picked on the deck outlives a USB reconnect.
        override = weather = None
        if self.backdrop is not None:
            self.backdrop.stop()
            override, weather = self.backdrop.override, self.backdrop.weather
        backdrop = self.backdrop = Backdrop(
            self.deck, self.cfg.background, self.config_dir,
            paused=lambda: self._dimmed,
            override=override,
            weather=weather,
        )
        deps.backdrop = backdrop
        push = backdrop.set_key_image

        def on_change(page: PageDef) -> None:
            assert self.deck is not None
            # Tear down the previous page so its widgets unsubscribe from
            # services. Without this, an old MprisWidget would keep pushing
            # album art to its old key index even after we navigate away.
            if self.active is not None:
                self.active.dispose()
            backdrop.show(page.background)
            self.active = ActivePage(
                page,
                deck_cols=self.deck.cols,
                deck_rows=self.deck.rows,
                deps=deps,
                push=push,
            )
            self._draw_active()

        self.page_stack = PageStack(self.pages, self.cfg, on_change=on_change)

    def _draw_active(self) -> None:
        import time
        assert self.deck is not None and self.active is not None
        assert self.backdrop is not None
        # Every key gets drawn, used or not, so stale keys from a deeper page
        # don't linger.
        self.backdrop.draw_page(self.active.render())
        self._page_drawn_at = time.monotonic()

    def _on_key(self, idx: int, pressed: bool) -> None:
        import time
        self._last_activity = time.monotonic()
        # Wake from idle-dim before processing the press, so users see
        # full brightness for the action they're doing.
        if self._dimmed and self.deck is not None and self.cfg is not None:
            try:
                self.deck.set_brightness(self.cfg.brightness)
                self._dimmed = False
                log.info("auto-dim: woke (key %d)", idx)
            except Exception:
                log.exception("wake brightness restore failed")
        if self.active is None or self.page_stack is None:
            return
        if pressed:
            since_draw = time.monotonic() - self._page_drawn_at
            if since_draw < PAGE_SETTLE_SECONDS:
                log.info("dropped key %d, %d ms after page draw", idx, since_draw * 1000)
                return
            if self.backdrop is not None:
                self.backdrop.ripple(idx)
            self.active.handle_press(idx)
        else:
            ctx = ActionContext(page_stack=self.page_stack, secrets=self.secrets)
            self.active.handle_release(idx, ctx)


def main() -> int:
    ap = argparse.ArgumentParser(prog="deckctl")
    ap.add_argument(
        "--config-dir",
        default=os.environ.get(
            "DECKCTL_CONFIG", str(Path("~/.config/deckctl").expanduser())
        ),
        help="config directory (default: ~/.config/deckctl)",
    )
    ap.add_argument("-v", "--verbose", action="store_true")
    commands = ap.add_subparsers(dest="command", title="commands",
                                 description="With no command, runs the daemon.")
    background = commands.add_parser(
        "background", help="change the animated background until the next reload or restart")
    background.add_argument(
        "name", nargs="?",
        help="an effect, a file in backgrounds/, none, next, or reset (back to the "
             "config); leave out to list them")
    args = ap.parse_args()

    if args.command == "background":
        return run_background_command(args.name)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    # PIL spams per-PNG decoder debug lines; never interesting.
    logging.getLogger("PIL").setLevel(logging.INFO)

    daemon = Daemon(Path(args.config_dir))
    daemon.start()
    return 0


if __name__ == "__main__":
    sys.exit(main())
