"""A key that changes while its page is being drawn must not end up stale."""

import pytest

from deckctl.__main__ import Daemon
from deckctl.config import load_deck_config, load_pages
from deckctl.widgets.weather import WeatherWidget
from test_backdrop import FakeDeck

MAIN = """
[page]
name = "main"
background = "weather"

[[keys]]
pos = [0, 0]
type = "weather"
location = "1,2"
"""


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    monkeypatch.setattr(WeatherWidget, "_poll_loop", lambda self: None)
    (tmp_path / "pages").mkdir()
    (tmp_path / "pages" / "main.toml").write_text(MAIN)
    (tmp_path / "deck.toml").write_text('[deck]\ndefault_page = "main"\n')
    d = Daemon(tmp_path)
    d.cfg = load_deck_config(tmp_path / "deck.toml")
    d.pages = load_pages(tmp_path / "pages")
    d.deck = FakeDeck()
    d._build_active_page()
    yield d
    d.backdrop.stop()


def during_the_draw(d, happen):
    """Draw the page, with `happen` in between rendering its keys and drawing them."""
    draw_page = d.backdrop.draw_page

    def late(images):
        happen()
        draw_page(images)

    d.backdrop.draw_page = late
    try:
        d._draw_active()
    finally:
        d.backdrop.draw_page = draw_page


def shown(d, idx):
    return d.backdrop._keys[idx][0]


def test_weather_that_arrives_during_the_draw_is_shown(daemon):
    widget = daemon.active.widgets[0]

    def fetched():
        widget._state = (42.0, 61, False)
        widget.invalidate()

    during_the_draw(daemon, fetched)
    assert shown(daemon, 0).info.get("weather") == (61, False)
    assert daemon.backdrop._frames.name == "rain"

    # And later changes still go straight through.
    widget._state = (30.0, 73, False)
    widget.invalidate()
    assert shown(daemon, 0).info["weather"] == (73, False)


def test_a_key_removed_during_the_draw_is_blank(daemon):
    # As when a device leaves a dynamic list: the widget goes, then its image.
    def removed():
        daemon.active._remove_widget(0)
        daemon.active._push(0, None)

    during_the_draw(daemon, removed)
    assert shown(daemon, 0) is None


def test_a_page_closed_during_its_draw_does_not_touch_the_next_one(daemon):
    pushed = []
    daemon.active._push_now = lambda idx, image: pushed.append(idx)

    def closed():
        daemon.active.widgets[0].invalidate()
        daemon.active.dispose()

    during_the_draw(daemon, closed)
    assert pushed == []
