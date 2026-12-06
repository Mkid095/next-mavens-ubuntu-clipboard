"""A raw X11 selection *requestor* (the client side of the ICCCM protocol).

Speaks the protocol directly through libX11 so the native clipboard
owner can be tested against something other than GTK — including the
parts GTK never uses (TIMESTAMP, MULTIPLE, refused targets).

While waiting for the owner's answer the test process pumps the GLib
main loop, because the owner lives in the same process and serves its
requests from that loop.
"""

import ctypes
import time

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from mavens_clipboard.x11clip import _XEVENT_LONGS, _XSelectionEvent  # noqa: E402

_PROPERTY_CHANGE_MASK = 1 << 22
_SELECTION_NOTIFY = 31


def pump(seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not GLib.MainContext.default().iteration(False):
            time.sleep(0.002)


class SelectionClient:
    def __init__(self) -> None:
        c = ctypes
        lib = ctypes.CDLL("libX11.so.6")
        lib.XOpenDisplay.argtypes = [c.c_char_p]
        lib.XOpenDisplay.restype = c.c_void_p
        lib.XCloseDisplay.argtypes = [c.c_void_p]
        lib.XDefaultRootWindow.argtypes = [c.c_void_p]
        lib.XDefaultRootWindow.restype = c.c_ulong
        lib.XCreateSimpleWindow.argtypes = [
            c.c_void_p, c.c_ulong, c.c_int, c.c_int, c.c_uint, c.c_uint,
            c.c_uint, c.c_ulong, c.c_ulong]
        lib.XCreateSimpleWindow.restype = c.c_ulong
        lib.XDestroyWindow.argtypes = [c.c_void_p, c.c_ulong]
        lib.XSync.argtypes = [c.c_void_p, c.c_int]
        lib.XFlush.argtypes = [c.c_void_p]
        lib.XInternAtom.argtypes = [c.c_void_p, c.c_char_p, c.c_int]
        lib.XInternAtom.restype = c.c_ulong
        lib.XSelectInput.argtypes = [c.c_void_p, c.c_ulong, c.c_long]
        lib.XConvertSelection.argtypes = [
            c.c_void_p, c.c_ulong, c.c_ulong, c.c_ulong, c.c_ulong, c.c_ulong]
        lib.XChangeProperty.argtypes = [
            c.c_void_p, c.c_ulong, c.c_ulong, c.c_ulong, c.c_int, c.c_int,
            c.c_void_p, c.c_int]
        lib.XDeleteProperty.argtypes = [c.c_void_p, c.c_ulong, c.c_ulong]
        lib.XCheckTypedEvent.argtypes = [c.c_void_p, c.c_int, c.c_void_p]
        lib.XCheckTypedEvent.restype = c.c_int
        lib.XGetWindowProperty.argtypes = [
            c.c_void_p, c.c_ulong, c.c_ulong, c.c_long, c.c_long, c.c_int,
            c.c_ulong, c.POINTER(c.c_ulong), c.POINTER(c.c_int),
            c.POINTER(c.c_ulong), c.POINTER(c.c_ulong), c.POINTER(c.c_void_p)]
        lib.XGetWindowProperty.restype = c.c_int
        lib.XFree.argtypes = [c.c_void_p]
        self.lib = lib
        self.dpy = lib.XOpenDisplay(None)
        if not self.dpy:
            raise RuntimeError("no X display")
        self.win = lib.XCreateSimpleWindow(
            self.dpy, lib.XDefaultRootWindow(self.dpy), -1, -1, 1, 1, 0, 0, 0)
        lib.XSelectInput(self.dpy, self.win, _PROPERTY_CHANGE_MASK)
        self.clipboard = self.atom("CLIPBOARD")

    # -- helpers -----------------------------------------------------------

    def atom(self, name: str) -> int:
        return self.lib.XInternAtom(self.dpy, name.encode(), 0)

    def close(self) -> None:
        self.lib.XDestroyWindow(self.dpy, self.win)
        self.lib.XSync(self.dpy, 0)
        self.lib.XCloseDisplay(self.dpy)

    def _wait_notify(self, timeout=3.0):
        buf = (ctypes.c_long * _XEVENT_LONGS)()
        deadline = time.monotonic() + timeout
        while not self.lib.XCheckTypedEvent(self.dpy, _SELECTION_NOTIFY, buf):
            if time.monotonic() > deadline:
                raise TimeoutError("the owner never answered the selection request")
            if not GLib.MainContext.default().iteration(False):
                time.sleep(0.001)
        return ctypes.cast(buf, ctypes.POINTER(_XSelectionEvent)).contents

    def _read(self, prop: int):
        c = ctypes
        actual, fmt = c.c_ulong(0), c.c_int(0)
        nitems, after = c.c_ulong(0), c.c_ulong(0)
        data = c.c_void_p()
        st = self.lib.XGetWindowProperty(
            self.dpy, self.win, prop, 0, 1 << 24, 1, 0,
            c.byref(actual), c.byref(fmt), c.byref(nitems), c.byref(after),
            c.byref(data))
        assert st == 0
        if not data.value:
            return actual.value, fmt.value, b""
        try:
            if fmt.value == 8:
                raw = ctypes.string_at(data.value, nitems.value)
            else:
                items = (c.c_ulong * nitems.value).from_address(data.value)
                raw = b"".join(int(v).to_bytes(4, "little") for v in items)
        finally:
            self.lib.XFree(data.value)
        return actual.value, fmt.value, raw

    # -- requests ------------------------------------------------------------

    def convert(self, target: int):
        """Ask for one target. Returns ``(type, format, bytes)`` or None
        when the owner refuses it."""
        prop = self.atom("_MAVENS_TEST_PROP")
        self.lib.XDeleteProperty(self.dpy, self.win, prop)
        self.lib.XConvertSelection(self.dpy, self.clipboard, target, prop, self.win, 0)
        self.lib.XFlush(self.dpy)
        event = self._wait_notify()
        assert event.target == target
        if not event.property:
            return None  # refused: notify with property None
        return self._read(prop)

    def convert_multiple(self, targets):
        """ICCCM MULTIPLE: several targets in one round trip.
        Returns ``{target: bytes | None}`` (None = struck out)."""
        prop = self.atom("_MAVENS_TEST_MULTIPLE")
        slots = [self.atom(f"_MAVENS_TEST_SLOT{i}") for i in range(len(targets))]
        pairs = []
        for target, slot in zip(targets, slots):
            pairs += [target, slot]
        array = (ctypes.c_ulong * len(pairs))(*pairs)
        for p in [prop, *slots]:
            self.lib.XDeleteProperty(self.dpy, self.win, p)
        self.lib.XChangeProperty(self.dpy, self.win, prop, self.atom("ATOM_PAIR"),
                                 32, 0, array, len(pairs))
        self.lib.XConvertSelection(self.dpy, self.clipboard, self.atom("MULTIPLE"),
                                   prop, self.win, 0)
        self.lib.XFlush(self.dpy)
        event = self._wait_notify()
        assert event.property == prop
        _type, fmt, raw = self._read(prop)
        assert fmt == 32
        answered = [int.from_bytes(raw[i:i + 4], "little")
                    for i in range(0, len(raw), 4)]
        out = {}
        for i, target in enumerate(targets):
            slot = answered[2 * i + 1]
            out[target] = self._read(slot)[2] if slot else None
        return out

    def convert_without_waiting(self, target: int) -> None:
        """Fire a request and return before the owner can answer (used to
        simulate a requestor that dies mid-request)."""
        prop = self.atom("_MAVENS_TEST_GONE")
        self.lib.XConvertSelection(self.dpy, self.clipboard, target, prop, self.win, 0)
        self.lib.XFlush(self.dpy)
