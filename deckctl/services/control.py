"""Lets `deckctl background …` in a terminal talk to the running daemon.

A small object on the session bus. Changes made here are the same as pressing
the `background` key: they cover every page and are never saved.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable

import dbus
import dbus.service

if TYPE_CHECKING:
    from ..backdrop import Backdrop

BUS_NAME = "org.deckctl"
PATH = "/org/deckctl"
IFACE = "org.deckctl.Background"


class ControlError(dbus.DBusException):
    _dbus_error_name = "org.deckctl.Error"


class ControlService(dbus.service.Object):
    def __init__(self, backdrop: "Callable[[], Backdrop | None]"):
        # Fails if another daemon already has the name, instead of queueing.
        name = dbus.service.BusName(BUS_NAME, dbus.SessionBus(), do_not_queue=True)
        super().__init__(name, PATH)
        self._get = backdrop

    def _backdrop(self) -> "Backdrop":
        backdrop = self._get()
        if backdrop is None:
            raise ControlError("the Stream Deck isn't connected")
        return backdrop

    @dbus.service.method(IFACE, out_signature="sas")
    def List(self):
        """What is showing now, and everything that could be."""
        backdrop = self._backdrop()
        return backdrop.name, backdrop.choices()

    @dbus.service.method(IFACE, in_signature="s", out_signature="s")
    def Set(self, name):
        backdrop = self._backdrop()
        if not backdrop.knows(str(name)):
            raise ControlError(
                f"no background named {str(name)!r}; try: {', '.join(backdrop.choices())}")
        backdrop.use(str(name))
        return backdrop.name

    @dbus.service.method(IFACE, out_signature="s")
    def Next(self):
        backdrop = self._backdrop()
        backdrop.next()
        return backdrop.name

    @dbus.service.method(IFACE, out_signature="s")
    def Reset(self):
        backdrop = self._backdrop()
        backdrop.use(None)
        return backdrop.name


def run_background_command(what: str | None) -> int:
    """The terminal side. Returns the exit code."""
    import sys

    try:
        remote = dbus.Interface(dbus.SessionBus().get_object(BUS_NAME, PATH), IFACE)
        if what is None:
            current, choices = remote.List()
            for choice in choices:
                # The config may name a file without its suffix.
                mark = "*" if current in (choice, choice.rpartition(".")[0]) else " "
                print(mark, choice)
        elif what == "next":
            print(remote.Next())
        elif what == "reset":
            print(remote.Reset())
        else:
            print(remote.Set(what))
    except dbus.DBusException as e:
        if e.get_dbus_name() == "org.freedesktop.DBus.Error.ServiceUnknown":
            print("deckctl: the daemon isn't running", file=sys.stderr)
        else:
            print(f"deckctl: {e.get_dbus_message()}", file=sys.stderr)
        return 1
    return 0
