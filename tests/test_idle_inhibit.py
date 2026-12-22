"""The Awake hold comes back after a restart, and only if it was on."""

import pytest

from deckctl.services import idle_inhibit
from deckctl.services.idle_inhibit import IdleInhibitService


class FakeProc:
    def __init__(self, *args, **kwargs):
        self.code = None

    def poll(self):
        return self.code

    def terminate(self):
        self.code = -15

    def wait(self, timeout=None):
        return self.code


@pytest.fixture
def start(tmp_path, monkeypatch):
    """Starts a service the way the daemon does, without real inhibitors."""
    monkeypatch.setattr(idle_inhibit.subprocess, "Popen", FakeProc)
    monkeypatch.setattr(idle_inhibit.shutil, "which", lambda name: name)

    def _start():
        service = IdleInhibitService(marker=tmp_path / "deckctl" / "awake")
        service.restore()
        return service

    return _start


def test_off_stays_off(start):
    start().shutdown()
    assert not start().is_inhibited()


def test_on_survives_a_restart(start):
    first = start()
    first.toggle()
    first.shutdown()
    assert not first.is_inhibited()  # nothing leaks from the old daemon
    assert start().is_inhibited()


def test_on_survives_systemd_killing_the_hold_first(start):
    first = start()
    first.toggle()
    first._proc.terminate()  # systemd signals the whole service at once
    assert not first.is_inhibited()  # e.g. a key redraw noticing
    first.shutdown()
    assert start().is_inhibited()


def test_on_survives_a_crash(start):
    start().toggle()  # no shutdown() at all
    assert start().is_inhibited()


def test_switching_it_off_is_remembered_too(start):
    first = start()
    first.toggle()
    first.shutdown()
    second = start()
    second.toggle()
    second.shutdown()
    assert not start().is_inhibited()
