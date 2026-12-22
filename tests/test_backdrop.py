"""The animated background stays behind the keys and out of the way."""

import time

import pytest
from PIL import Image

from deckctl.__main__ import Daemon
from deckctl.backdrop import EFFECTS, Backdrop, Painter
from deckctl.config import BackgroundConfig, load_deck_config, load_pages
from deckctl.icons import IconResolver
from deckctl.render import overlay_progress_arc, render_key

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
    for i in range(15):
        b.set_key_image(i, None)
    first = dict(deck.images)
    b.tick()
    b.stop()
    assert max(brightest(im) for im in first.values()) > 30
    assert any(deck.images[i].tobytes() != first[i].tobytes() for i in first)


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
    seen, frames = [], set()
    for _ in switcher.backdrop.choices():
        press(switcher)
        seen.append(switcher.backdrop.name)
        image = switcher.deck.images[14]  # an unused key: background only
        frames.add(image.tobytes() if image else None)
    assert seen == ["embers", "wall.png", "none", "aurora", "stars"]
    assert len(frames) == 5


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
