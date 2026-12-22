"""`deckctl background …` against a daemon, on a private session bus."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

SCRIPT = r'''
import subprocess, sys
from pathlib import Path
sys.path[:0] = [sys.argv[1], sys.argv[1] + "/tests"]
from deckctl.services.mpris import start_glib_loop
from deckctl.services.control import ControlService
from deckctl.__main__ import Daemon
from test_backdrop import FakeDeck

def cli(*args):
    r = subprocess.run([sys.executable, "-m", "deckctl", "background", *args],
                       cwd=sys.argv[1], capture_output=True, text=True, timeout=20)
    return r.returncode, r.stdout.strip(), r.stderr.strip()

assert cli("stars") == (1, "", "deckctl: the daemon isn't running")

config = Path(sys.argv[2])
start_glib_loop()
d = Daemon(config)
control = ControlService(lambda: d.backdrop)
assert cli("stars") == (1, "", "deckctl: the Stream Deck isn't connected")

d._load_config()
d.deck = FakeDeck()
d._build_active_page()
key = d.deck.images[0].tobytes()
assert cli("embers") == (0, "embers", "")
assert d.backdrop.name == "embers"
assert d.deck.images[0].tobytes() != key  # the key on the deck follows along
code, listed, _ = cli()
assert code == 0 and "* embers" in listed and "  stars" in listed and listed.endswith("  none")
choices = d.backdrop.choices()
assert cli("next") == (0, choices[choices.index("embers") + 1], "")
assert cli("reset") == (0, "stars", "")
code, _, err = cli("typo")
assert code == 1 and "no background named 'typo'; try: aurora" in err
assert d.backdrop.name == "stars"
d.backdrop.stop()
print("all good")
'''


@pytest.mark.skipif(shutil.which("dbus-run-session") is None, reason="needs dbus-run-session")
def test_the_command_drives_a_running_daemon(tmp_path):
    (tmp_path / "pages").mkdir()
    (tmp_path / "pages" / "main.toml").write_text(
        '[page]\nname = "main"\n[[keys]]\npos = [0, 0]\ntype = "background"\n')
    (tmp_path / "deck.toml").write_text('[background]\neffect = "stars"\n')
    r = subprocess.run(
        ["dbus-run-session", "--", sys.executable, "-c", SCRIPT, str(REPO), str(tmp_path)],
        capture_output=True, text=True, timeout=60)
    assert r.stdout.strip().endswith("all good"), r.stdout + r.stderr
