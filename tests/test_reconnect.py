"""The watchdog brings the deck back however long it takes."""

import threading
import time

import pytest

import deckctl.__main__ as main_mod
from deckctl.__main__ import Daemon
from deckctl.config import load_deck_config, load_pages
from deckctl.deck import DeckHandle

MAIN = """
[page]
name = "main"

[[keys]]
pos = [0, 0]
type = "command"
label = "Hi"
on_press = "back"
"""


class FakeDeck:
    cols, rows, key_count, key_size = 5, 3, 15, (72, 72)

    def __init__(self):
        self.connected = True
        self.reader_alive = True
        self.closed = False
        self.images = {}

    def check(self):
        if not self.reader_alive:
            self.connected = False
        return self.connected

    def set_key_image(self, idx, image):
        self.images[idx] = image

    def set_brightness(self, percent):
        pass

    def set_key_callback(self, fn):
        pass

    def close(self):
        self.closed = True


class Opener:
    """Stands in for DeckHandle: fails `failures` times, then opens a deck."""

    def __init__(self, failures=0):
        self.failures = failures
        self.opened = []

    def __call__(self, serial=None):
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("no Stream Deck devices found")
        deck = FakeDeck()
        self.opened.append(deck)
        return deck


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "main.toml").write_text(MAIN)
    deck_toml = tmp_path / "deck.toml"
    deck_toml.write_text('[deck]\ndefault_page = "main"\n')
    monkeypatch.setattr(main_mod, "RECONNECT_SECONDS", 0.01)

    d = Daemon(tmp_path)
    d.cfg = load_deck_config(deck_toml)
    d.pages = load_pages(pages)
    yield d
    d.stop()


def run_watchdog(d, monkeypatch):
    """Run the watchdog with a 1 ms tick instead of 1 s."""
    wait = d._stop.wait
    monkeypatch.setattr(d._stop, "wait", lambda t=None: wait(min(t or 1, 0.001)))
    threading.Thread(target=d._watchdog_loop, daemon=True).start()


def until(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return False


def test_a_dead_reader_gets_the_deck_reopened(daemon, monkeypatch):
    opener = Opener()
    monkeypatch.setattr(main_mod, "DeckHandle", opener)
    daemon._open_deck()
    first = daemon.deck
    run_watchdog(daemon, monkeypatch)

    first.reader_alive = False  # what a USB reset on resume does

    assert until(lambda: len(opener.opened) == 2)
    assert first.closed
    assert daemon.deck is opener.opened[1]
    assert daemon.deck.images  # the page was drawn on the new deck


def test_it_keeps_trying_past_a_long_absence(daemon, monkeypatch):
    opener = Opener()
    monkeypatch.setattr(main_mod, "DeckHandle", opener)
    daemon._open_deck()
    run_watchdog(daemon, monkeypatch)

    opener.failures = 25  # the old watchdog gave up, and exited, after 3
    daemon.deck.connected = False

    assert until(lambda: len(opener.opened) == 2)
    assert not daemon._stop.is_set()


def test_starting_without_a_deck_waits_for_one(daemon, monkeypatch):
    opener = Opener(failures=5)
    monkeypatch.setattr(main_mod, "DeckHandle", opener)
    assert daemon.deck is None
    run_watchdog(daemon, monkeypatch)

    assert until(lambda: daemon.deck is not None)
    assert daemon.deck.images


def test_reopening_restarts_the_idle_dim_timer(daemon, monkeypatch):
    monkeypatch.setattr(main_mod, "DeckHandle", Opener())
    daemon._dimmed = True
    daemon._open_deck()
    assert not daemon._dimmed
    assert time.monotonic() - daemon._last_activity < 1


class ClosedLibraryDeck:
    def is_open(self):
        return False


def test_check_reports_a_device_the_reader_closed():
    handle = DeckHandle.__new__(DeckHandle)
    handle._deck = ClosedLibraryDeck()
    handle.connected = True
    assert handle.check() is False
    assert handle.connected is False
