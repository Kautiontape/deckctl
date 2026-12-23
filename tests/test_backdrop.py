"""The animated background stays behind the keys and out of the way."""

import time

import pytest
from PIL import Image

from deckctl.__main__ import Daemon
from deckctl import backdrop as backdrop_module
from deckctl.backdrop import Backdrop, weather_effect
from deckctl.config import BackgroundConfig, load_deck_config, load_pages
from deckctl.effects import EFFECTS, Painter
from deckctl.icons import IconResolver
from deckctl.render import icon_color, let_backdrop_through, overlay_progress_arc, render_key
from deckctl.widgets import WidgetDeps
from deckctl.widgets.mpris import MprisWidget, art_palette
from deckctl.widgets.weather import WeatherWidget

SIZE = (72, 72)


class FakeDeck:
    cols, rows, key_count, key_size, connected = 5, 3, 15, SIZE, True

    def __init__(self):
        self.images = {}
        self.writes = 0

    def set_key_image(self, idx, image):
        self.images[idx] = image
        self.writes += 1

    # "Encoding" is the raw pixels, so tests can look at what was sent.
    def encode_key(self, image, quality):
        return image.tobytes()

    def write_key(self, idx, native):
        self.set_key_image(idx, Image.frombytes("RGB", SIZE, native))

    def set_brightness(self, percent):
        pass


def key(label="Hi", bg=(0, 0, 0)):
    return render_key(size=SIZE, icons=IconResolver([]), label=label, bg=bg)


def make(tmp_path, effect="aurora", **cfg):
    """A backdrop whose loop is ticked by the test, not by its thread."""
    cfg = {"fps": 2, "loop_seconds": 4, **cfg}
    deck = FakeDeck()
    b = Backdrop(deck, BackgroundConfig(effect=effect, **cfg), tmp_path, paused=lambda: True)
    b.show(None)
    return b, deck


def brightest(image):
    return max(high for _, high in image.getextrema())


@pytest.mark.parametrize("name", sorted(EFFECTS))
def test_every_effect_shows_and_moves(tmp_path, name):
    b, deck = make(tmp_path, name)
    blank = key(label=None)
    b.draw_page({i: blank for i in range(15)})
    laps = [dict(deck.images)]
    for _ in range(7):
        b.tick()
        laps.append(dict(deck.images))
    b.stop()
    assert max(brightest(im) for lap in laps for im in lap.values()) > 40
    assert any(lap[i].tobytes() != laps[0][i].tobytes() for lap in laps for i in lap)


def test_text_is_untouched_and_the_black_around_it_is_not(tmp_path):
    b, deck = make(tmp_path)
    plain = key()
    b.set_key_image(6, plain)
    b.stop()
    sent = deck.images[6]
    # Small text is antialiased, so its strokes are bright but not pure white.
    strokes = [(x, y) for x in range(72) for y in range(72) if plain.getpixel((x, y))[0] > 200]
    assert strokes
    assert all(abs(a - b) <= 20 for p in strokes
               for a, b in zip(sent.getpixel(p), plain.getpixel(p)))
    assert brightest(sent.crop((0, 0, 72, 40))) > 0


@pytest.mark.parametrize("image", [key(bg=(60, 30, 30)), Image.new("RGB", SIZE)])
def test_lit_keys_and_art_stay_solid(tmp_path, image):
    b, deck = make(tmp_path)
    b.set_key_image(6, image)
    writes = deck.writes
    b.tick()
    b.stop()
    assert deck.images[6] is image
    assert deck.writes == writes


def test_the_hold_ring_keeps_the_background():
    assert "backdrop" in overlay_progress_arc(key(), 0.5).info


def test_a_redrawn_key_is_not_overwritten_by_a_cached_frame(tmp_path):
    b, deck = make(tmp_path)
    b.set_key_image(6, key("Old"))
    for _ in range(8):  # a whole lap, so every frame of "Old" is cached
        b.tick()
    lit = key("New", bg=(60, 30, 30))
    b.set_key_image(6, lit)
    b.tick()
    b.stop()
    assert deck.images[6] is lit


def test_no_effect_passes_images_straight_through(tmp_path):
    b, deck = make(tmp_path, "none")
    image = key()
    b.set_key_image(6, image)
    assert deck.images[6] is image
    assert b._thread is None


def test_an_unknown_name_is_the_same_as_none(tmp_path):
    b, deck = make(tmp_path, "typo")
    b.set_key_image(6, None)
    assert deck.images[6] is None


def test_a_gif_in_the_backgrounds_folder_plays(tmp_path):
    (tmp_path / "backgrounds").mkdir()
    red, blue = Image.new("RGB", (50, 30), "red"), Image.new("RGB", (50, 30), "blue")
    red.save(tmp_path / "backgrounds" / "blink.gif", save_all=True,
             append_images=[blue], duration=500, loop=0)
    b, deck = make(tmp_path, "blink")
    b.set_key_image(0, None)
    r, _, bl = deck.images[0].getpixel((36, 36))
    assert r > bl
    b.tick()
    b.stop()
    r, _, bl = deck.images[0].getpixel((36, 36))
    assert bl > r


def test_a_still_picture_needs_no_thread(tmp_path):
    (tmp_path / "backgrounds").mkdir()
    Image.new("RGB", (50, 30), "red").save(tmp_path / "backgrounds" / "wall.png")
    b, deck = make(tmp_path, "wall")
    b.set_key_image(0, None)
    assert deck.images[0].getpixel((36, 36))[0] > 50
    assert b._thread is None


def test_a_page_can_turn_it_off_and_dimming_pauses_it(tmp_path):
    (tmp_path / "pages").mkdir()
    (tmp_path / "pages" / "main.toml").write_text('[page]\nname = "main"\n')
    (tmp_path / "pages" / "calm.toml").write_text('[page]\nname = "calm"\nbackground = "none"\n')
    (tmp_path / "deck.toml").write_text('[background]\neffect = "aurora"\nfps = 10\n')
    d = Daemon(tmp_path)
    d.cfg = load_deck_config(tmp_path / "deck.toml")
    d.pages = load_pages(tmp_path / "pages")
    d.deck = deck = FakeDeck()
    d._build_active_page()
    try:
        drawn = deck.writes
        time.sleep(0.35)
        assert deck.writes > drawn

        d._dimmed = True
        time.sleep(0.15)
        drawn = deck.writes
        time.sleep(0.25)
        assert deck.writes == drawn
        d._dimmed = False

        d.page_stack.push("calm")
        assert all(image is None for image in deck.images.values())
        drawn = deck.writes
        time.sleep(0.7)
        assert deck.writes == drawn

        d.page_stack.back()
        drawn = deck.writes
        time.sleep(0.35)
        assert deck.writes > drawn
    finally:
        d.backdrop.stop()


@pytest.fixture
def switcher(tmp_path):
    """A daemon with a `background` key at 0 and a second page behind key 1."""
    (tmp_path / "pages").mkdir()
    (tmp_path / "backgrounds").mkdir()
    Image.new("RGB", (50, 30), "red").save(tmp_path / "backgrounds" / "wall.png")
    (tmp_path / "pages" / "main.toml").write_text(
        '[page]\nname = "main"\n[[keys]]\npos = [0, 0]\ntype = "background"\nlong_press_ms = 20\n')
    (tmp_path / "pages" / "calm.toml").write_text('[page]\nname = "calm"\nbackground = "none"\n')
    config = tmp_path / "deck.toml"
    config.write_text('[background]\neffect = "stars"\nfps = 0.5\n')
    d = Daemon(tmp_path)
    d._load_config()
    d.deck = FakeDeck()
    d._build_active_page()
    d.saved = config.read_text()
    yield d
    assert config.read_text() == d.saved
    d.backdrop.stop()


def press(d, held=0.0):
    d._page_drawn_at = 0.0
    d._on_key(0, True)
    time.sleep(held)
    d._on_key(0, False)


def test_tapping_goes_through_every_background_and_redraws(switcher):
    choices = switcher.backdrop.choices()
    seen, frames = [], set()
    for _ in choices:
        press(switcher)
        seen.append(switcher.backdrop.name)
        image = switcher.deck.images[14]  # an unused key: background only
        frames.add(image.tobytes() if image else None)
    start = choices.index("stars") + 1
    assert seen == choices[start:] + choices[:start]
    assert "wall.png" in seen and "none" in seen
    assert len(frames) > len(choices) / 2  # some leave that corner dark at first


def test_holding_goes_back_to_the_config(switcher):
    press(switcher)
    press(switcher, held=0.06)
    assert switcher.backdrop.name == "stars"
    assert switcher.backdrop.override is None


def test_the_choice_follows_pages_and_reconnects_but_not_a_reload(switcher):
    press(switcher)
    switcher.page_stack.push("calm")
    assert switcher.backdrop.name == "embers"
    switcher._build_active_page()  # what a reconnect does
    assert switcher.backdrop.name == "embers"
    switcher.reload()
    assert switcher.backdrop.name == "stars"


def centre(image):
    """Horizontal centre of brightness."""
    grey = image.convert("L")
    data, total, weighted = grey.load(), 0, 0
    for y in range(grey.height):
        for x in range(grey.width):
            total += data[x, y]
            weighted += x * data[x, y]
    return weighted / total


def test_slow_movement_does_not_snap_to_whole_pixels():
    at = []
    for i in range(12):
        p = Painter((126, 72), [])
        p.glow(0.5 + i * 0.25 / 126, 0.5, 0.1)
        at.append(centre(p.image))
    steps = [b - a for a, b in zip(at, at[1:])]
    assert all(0.2 < s < 0.3 for s in steps), steps


def test_more_fps_does_not_speed_the_loop_up(tmp_path):
    for fps in (5, 30):
        b, _ = make(tmp_path, fps=fps, loop_seconds=20)
        b.stop()
        assert b._frames.count / b._frames.fps == pytest.approx(20)


def test_a_gif_keeps_its_own_speed(tmp_path):
    (tmp_path / "backgrounds").mkdir()
    frames = [Image.new("RGB", (50, 30), (i * 20, 0, 0)) for i in range(10)]
    frames[0].save(tmp_path / "backgrounds" / "fade.gif", save_all=True,
                   append_images=frames[1:], duration=130, loop=0)
    b, _ = make(tmp_path, "fade", fps=15)
    b.stop()
    assert b._frames.count / b._frames.fps == pytest.approx(1.3, abs=0.07)


# ─── backgrounds that follow the keys ─────────────────────────────────────


def icon(color):
    """A see-through key with a solid square of `color` for an icon."""
    image = Image.new("RGB", SIZE)
    image.paste(color, (20, 20, 52, 52))
    let_backdrop_through(image)
    return image


def noted(**info):
    """A solid key, like album art, with a widget's notes on it."""
    image = Image.new("RGB", SIZE, (30, 30, 30))
    image.info.update(info)
    return image


def lap(b, deck, idx):
    """What one key shows over a whole loop."""
    out = []
    for _ in range(b._frames.count):
        b.tick()
        out.append(deck.images[idx].tobytes())
    return out


def total(images):
    """Red, green and blue summed over raw frames."""
    return [sum(sum(im[c::3]) for im in images) for c in range(3)]


def test_the_equalizer_takes_the_albums_colours_and_rests_when_paused(tmp_path):
    b, deck = make(tmp_path, "equalizer")
    b.draw_page({0: noted(playing=True, palette=((230, 20, 20),))})
    r, g, bl = total(lap(b, deck, 12))
    assert r > 5 * g and r > 5 * bl

    # The next track's cover changes every key, not just the one it's on.
    b.set_key_image(0, noted(playing=True, palette=((20, 20, 230),)))
    r, g, bl = total([deck.images[12].tobytes()] + lap(b, deck, 12))
    assert bl > 5 * r and bl > 5 * g

    b.set_key_image(0, noted(playing=False, palette=((20, 20, 230),)))
    paused = lap(b, deck, 12)
    b.stop()
    assert len(set(paused)) == 1
    assert max(paused[0]) > 0


def test_colours_from_the_config_beat_the_albums(tmp_path):
    b, deck = make(tmp_path, "equalizer", colors=["#00ff00"])
    b.draw_page({0: noted(playing=True, palette=((230, 20, 20),))})
    r, g, _ = total(lap(b, deck, 12))
    b.stop()
    assert g > 5 * r


def test_the_music_key_notes_what_plays():
    class Mpris:
        now = {"title": "T", "status": "Playing", "art_url": "x"}

        def subscribe(self, player, cb):
            return lambda: None

        def state(self, player):
            return self.now

        def art(self, url):
            return Image.new("RGB", (100, 100), (120, 10, 10))

    deps = WidgetDeps(icons=IconResolver([]), key_size=SIZE, font="DejaVu Sans", mpris=Mpris())
    widget = MprisWidget({}, deps)
    info = widget.render().info
    assert info["playing"] is True
    r, g, bl = info["palette"][0]
    assert r > 200 and g < 40 and bl < 40
    Mpris.now = {**Mpris.now, "status": "Paused", "art_url": None}
    info = widget.render().info
    assert info["playing"] is False and "palette" not in info
    Mpris.now = None
    assert widget.render().info["playing"] is False


def test_a_cover_with_no_colour_still_gives_a_palette():
    assert art_palette(Image.new("RGB", (80, 80)))
    assert art_palette(Image.new("RGB", (80, 80), (255, 255, 255)))


def test_each_key_glows_in_its_icons_colour(tmp_path):
    b, deck = make(tmp_path, "glow")
    b.draw_page({0: icon((200, 0, 0)), 2: icon((0, 0, 120)), 4: icon((255, 255, 255))})

    def corner(idx):
        return total([deck.images[idx].crop((0, 0, 12, 72)).tobytes()])

    r, g, bl = corner(0)
    assert r > 100 and g == bl == 0
    r, g, bl = corner(2)
    assert bl > 100 and r == g == 0
    assert 0 < max(corner(4)) < corner(0)[0]  # white icons only get a faint glow
    assert brightest(deck.images[9]) == 0  # and unused keys none

    b.set_key_image(0, icon((0, 200, 0)))
    b.stop()
    r, g, bl = corner(0)
    assert g > 100 and r == bl == 0


def test_the_hold_ring_does_not_change_an_icons_colour():
    base = icon((0, 0, 200))
    assert icon_color(overlay_progress_arc(base, 0.9)) == icon_color(base) == (0, 0, 255)


@pytest.mark.parametrize("weather, effect", [
    ((0, True), "sunny"), ((1, False), "moon"), ((3, True), "clouds"), ((45, False), "clouds"),
    ((55, True), "rain"), ((67, True), "rain"), ((73, True), "snow"), ((81, False), "rain"),
    ((86, True), "snow"), ((96, True), "storm"), (None, "stars"),
])
def test_weather_picks_an_effect(weather, effect):
    assert weather_effect(weather) == effect


def test_the_weather_background_follows_the_key(tmp_path):
    b, deck = make(tmp_path, "weather")
    b.draw_page({0: key()})
    assert b._frames.name == "stars"  # nothing reported yet
    b.set_key_image(0, noted(weather=(61, True)))
    assert (b.name, b._frames.name) == ("weather", "rain")
    before = b._frames
    b.set_key_image(0, noted(weather=(63, True)))  # heavier, but the same effect
    assert b._frames is before
    b.draw_page({0: key()})  # another page, or the key is loading
    assert b._frames is before
    b.stop()
    again = Backdrop(deck, BackgroundConfig(effect="weather"), tmp_path,
                     paused=lambda: True, weather=b.weather)
    again.show(None)
    again.stop()
    assert again._frames.name == "rain"


def test_the_weather_key_notes_the_code_and_daylight(monkeypatch):
    monkeypatch.setattr(WeatherWidget, "_poll_loop", lambda self: None)
    deps = WidgetDeps(icons=IconResolver([]), key_size=SIZE, font="DejaVu Sans")
    widget = WeatherWidget({"location": "1,2"}, deps)
    assert "weather" not in widget.render().info
    widget._state = (50.0, 3, False)
    assert widget.render().info["weather"] == (3, False)


def test_the_music_key_is_see_through_without_a_cover():
    class Mpris:
        now = None  # the player is closed

        def subscribe(self, player, cb):
            return lambda: None

        def state(self, player):
            return self.now

    deps = WidgetDeps(icons=IconResolver([]), key_size=SIZE, font="DejaVu Sans", mpris=Mpris())
    widget = MprisWidget({}, deps)
    assert "backdrop" in widget.render().info
    Mpris.now = {"status": "Playing", "title": "Song", "art_url": None}
    assert "backdrop" in widget.render().info


# ─── press ripple ─────────────────────────────────────────────────────────


def test_a_ripple_stays_near_the_key_and_leaves_no_trace(tmp_path):
    b, deck = make(tmp_path, "stars")
    b.draw_page({i: icon((200, 0, 0)) for i in range(15)})
    before = {i: im.tobytes() for i, im in deck.images.items()}
    changed = set()
    b.ripple(0)
    end = time.monotonic() + 0.7
    while time.monotonic() < end:
        changed |= {i for i, im in dict(deck.images).items() if im.tobytes() != before[i]}
        time.sleep(0.01)
    b.stop()
    assert 0 in changed and changed <= {0, 1, 5, 6}
    assert {i: im.tobytes() for i, im in deck.images.items()} == before


def test_a_new_page_drops_the_ripple_and_no_background_has_none(tmp_path):
    b, deck = make(tmp_path, "stars")
    b.draw_page({})
    b.ripple(7)
    b.draw_page({7: key("New")})
    time.sleep(0.1)
    shown = deck.images[7].tobytes()
    b.set_key_image(7, key("New"))
    assert deck.images[7].tobytes() == shown
    b.stop()

    b, deck = make(tmp_path, "none")
    b.draw_page({})
    writes = deck.writes
    b.ripple(7)
    time.sleep(0.1)
    assert deck.writes == writes


# ─── kept frames ──────────────────────────────────────────────────────────


def test_coming_back_to_a_page_draws_nothing_again(tmp_path):
    b, deck = make(tmp_path, "stars")
    first, second = {i: key(f"A{i}") for i in range(15)}, {i: key(f"B{i}") for i in range(15)}
    encoded = []
    encode = deck.encode_key
    deck.encode_key = lambda image, quality: encoded.append(1) or encode(image, quality)
    seen = []
    for page in (first, second, first):
        encoded.clear()
        b.show("embers" if page is second else None)
        b.draw_page(page)
        seen.append(lap(b, deck, 6))
        made = len(encoded)
    b.stop()
    assert made == 0
    assert seen[0] == seen[2] != seen[1]


def test_kept_frames_have_a_limit(tmp_path, monkeypatch):
    frame = 72 * 72 * 3
    monkeypatch.setattr(backdrop_module, "CACHE_BYTES", 40 * frame)
    b, deck = make(tmp_path, "stars")
    for n in range(12):
        b.draw_page({i: key(f"{n}/{i}") for i in range(15)})
    size = sum(len(jpeg) for made in b._shelf.values() for jpeg in made.values())
    b.stop()
    assert b._shelf_bytes == size <= 40 * frame
