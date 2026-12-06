"""Native owner of the X11 CLIPBOARD selection — many targets at once.

Why this exists
---------------
This PyGI build exposes only single-target clipboard writers
(``set_text``, ``set_image``, ``set_data``); ``set_with_data`` and
``set_uris`` are missing, so GTK cannot publish a clip *natively*: a
copied file list could not be offered as ``text/uri-list`` to a file
manager and as paths to a text field at the same time, and rich text
could not be offered as ``text/html`` and still be plain text elsewhere.
So we own the selection ourselves and answer the ICCCM selection
protocol directly — the same thing ``xclip`` does, in-process.

Ownership here is all an app needs on this desktop: Mutter mirrors the
X11 CLIPBOARD into the Wayland clipboard (``meta-x11-selection.c``), so
Wayland-native apps paste from it too. (The reverse is impossible: Mutter
only lets the *keyboard-focused* Wayland client set the clipboard, so a
background helper can never write the Wayland clipboard directly.)

How it works
------------
An unmapped 1×1 window on our own X connection claims ``CLIPBOARD`` and
keeps every offered ``target -> bytes`` pair. A GLib I/O watch on the
connection answers each ``SelectionRequest`` on the daemon's main loop:

* ``TARGETS``    — the list of everything we offer
* ``TIMESTAMP``  — when we took ownership
* ``MULTIPLE``   — several targets in one round trip (old toolkits)
* ``DELETE`` / ``SAVE_TARGETS`` — accepted, no data
* anything else  — served when offered, refused otherwise

The selection stays ours for the life of the process, which is what
makes the clipboard persistent (Windows-style). Nothing is typed or
injected here.
"""

from __future__ import annotations

import ctypes
import logging
from contextlib import contextmanager

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

log = logging.getLogger(__name__)

_XA_ATOM = 4
_XA_INTEGER = 6
_SELECTION_CLEAR = 29
_SELECTION_REQUEST = 30
_SELECTION_NOTIFY = 31
_PROP_MODE_REPLACE = 0
_PROPERTY_CHANGE_MASK = 1 << 22
_XEVENT_LONGS = 24  # sizeof(XEvent) / sizeof(long)
_PROPERTY_ATOM = "_MAVENS_CLIPBOARD_PING"
_XFIXES_SET_SELECTION_OWNER = 0x1  # XFixesSetSelectionOwnerNotifyMask
_XFIXES_SELECTION_NOTIFY = 0       # subtype: the selection got a new owner

# libX11's default reaction to an X error is to abort the process. While
# one of our X calls is in flight the global handler is swapped for this
# no-op and restored afterwards (see ``_trapping``), so a requestor that
# dies mid-request can never take the daemon down. GTK's own handler is
# left exactly as it was.
_ERROR_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
_NOOP_ERROR_HANDLER = _ERROR_HANDLER(lambda *_args: 0)


class _XSelectionRequestEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("owner", ctypes.c_ulong),
        ("requestor", ctypes.c_ulong),
        ("selection", ctypes.c_ulong),
        ("target", ctypes.c_ulong),
        ("property", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
    ]


class _XSelectionEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("requestor", ctypes.c_ulong),
        ("selection", ctypes.c_ulong),
        ("target", ctypes.c_ulong),
        ("property", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
    ]


class _XFixesSelectionNotifyEvent(ctypes.Structure):
    """XFixes' "this selection just changed owner" notification."""

    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("subtype", ctypes.c_int),
        ("owner", ctypes.c_ulong),
        ("selection", ctypes.c_ulong),
        ("selection_timestamp", ctypes.c_ulong),
    ]


class _XPropertyEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("atom", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("state", ctypes.c_int),
    ]


def _bind(lib) -> None:
    c = ctypes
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
    lib.XInternAtom.argtypes = [c.c_void_p, c.c_char_p, c.c_int]
    lib.XInternAtom.restype = c.c_ulong
    lib.XGetAtomName.argtypes = [c.c_void_p, c.c_ulong]
    lib.XGetAtomName.restype = c.c_void_p
    lib.XSelectInput.argtypes = [c.c_void_p, c.c_ulong, c.c_long]
    lib.XConnectionNumber.argtypes = [c.c_void_p]
    lib.XConnectionNumber.restype = c.c_int
    lib.XExtendedMaxRequestSize.argtypes = [c.c_void_p]
    lib.XExtendedMaxRequestSize.restype = c.c_long
    lib.XMaxRequestSize.argtypes = [c.c_void_p]
    lib.XMaxRequestSize.restype = c.c_long
    lib.XSetSelectionOwner.argtypes = [c.c_void_p, c.c_ulong, c.c_ulong, c.c_ulong]
    lib.XGetSelectionOwner.argtypes = [c.c_void_p, c.c_ulong]
    lib.XGetSelectionOwner.restype = c.c_ulong
    lib.XChangeProperty.argtypes = [
        c.c_void_p, c.c_ulong, c.c_ulong, c.c_ulong, c.c_int, c.c_int,
        c.c_void_p, c.c_int]
    # XGetWindowProperty: dpy, window, property, offset, length, delete,
    # req_type, actual_type*, actual_format*, nitems*, bytes_after*, prop**
    # prop_return is a raw pointer slot — a char** slot would turn the
    # value into a Python bytes copy, and XFree() on that is free() on a
    # GIL-owned buffer: "free(): invalid pointer", SIGABRT.
    lib.XGetWindowProperty.argtypes = [
        c.c_void_p, c.c_ulong, c.c_ulong, c.c_long, c.c_long, c.c_int,
        c.c_ulong, c.POINTER(c.c_ulong), c.POINTER(c.c_int),
        c.POINTER(c.c_ulong), c.POINTER(c.c_ulong), c.POINTER(c.c_void_p)]
    lib.XGetWindowProperty.restype = c.c_int
    lib.XFree.argtypes = [c.c_void_p]
    lib.XSendEvent.argtypes = [c.c_void_p, c.c_ulong, c.c_int, c.c_long, c.c_void_p]
    lib.XSync.argtypes = [c.c_void_p, c.c_int]
    lib.XFlush.argtypes = [c.c_void_p]
    lib.XPending.argtypes = [c.c_void_p]
    lib.XPending.restype = c.c_int
    lib.XNextEvent.argtypes = [c.c_void_p, c.c_void_p]
    lib.XCheckWindowEvent.argtypes = [c.c_void_p, c.c_ulong, c.c_long, c.c_void_p]
    lib.XCheckWindowEvent.restype = c.c_int
    lib.XSetErrorHandler.argtypes = [_ERROR_HANDLER]
    lib.XSetErrorHandler.restype = _ERROR_HANDLER


class X11ClipboardOwner:
    """Owns the X11 CLIPBOARD with an arbitrary set of named targets."""

    def __init__(self) -> None:
        self._lib = None
        self._dpy = None
        self._win = 0
        self._watch = 0
        self._max_data = 0
        self._owned_at = 0
        self._data: dict[int, bytes] = {}
        self._order: list[int] = []
        # Every data transfer answered, for the caller's paste check.
        self.requests_served = 0
        self._ready = False            # connection + atoms all set up
        self._xfixes_base = 0          # event base of the XFixes extension (0 = none)
        self._announced = False        # has the X server told the WM we own the selection?

    # -- lifecycle ---------------------------------------------------------

    @property
    def available(self) -> bool:
        return self._dpy is not None

    def start(self) -> bool:
        """Open our X connection and arm the request handler. Idempotent.

        Must run on the GTK main thread: requests are answered from the
        default GLib main loop, so the selection must be served while
        that loop is running — which is the whole daemon lifetime.
        """
        if self._dpy is not None:
            return True
        try:
            lib = ctypes.CDLL("libX11.so.6")
        except OSError as exc:
            log.warning("native clipboard owner: libX11 unavailable (%s)", exc)
            return False
        _bind(lib)
        self._lib = lib
        dpy = lib.XOpenDisplay(None)
        if not dpy:
            self._lib = None
            log.warning("native clipboard owner: no X display — "
                        "clipboard publish disabled")
            return False
        self._dpy = dpy
        self._max_data = max(0, int(lib.XExtendedMaxRequestSize(dpy)
                                    or lib.XMaxRequestSize(dpy)) - 4096)
        win = 0
        with self._trapping():
            root = lib.XDefaultRootWindow(dpy)
            win = lib.XCreateSimpleWindow(dpy, root, -1, -1, 1, 1, 0, 0, 0)
            if win:
                lib.XSelectInput(dpy, win, _PROPERTY_CHANGE_MASK)
            self._sel_clipboard = lib.XInternAtom(dpy, b"CLIPBOARD", 0)
            self._a_targets = lib.XInternAtom(dpy, b"TARGETS", 0)
            self._a_timestamp = lib.XInternAtom(dpy, b"TIMESTAMP", 0)
            self._a_multiple = lib.XInternAtom(dpy, b"MULTIPLE", 0)
            self._a_atom_pair = lib.XInternAtom(dpy, b"ATOM_PAIR", 0)
            self._a_delete = lib.XInternAtom(dpy, b"DELETE", 0)
            self._a_save_targets = lib.XInternAtom(dpy, b"SAVE_TARGETS", 0)
            self._a_ping = lib.XInternAtom(dpy, _PROPERTY_ATOM.encode(), 0)
            self._win = win
            self._arm_xfixes(dpy, win)
            self._ready = True
        if not win:
            self._ready = False
            log.warning("native clipboard owner: could not create the owner window")
            self.stop()
            return False
        self._watch = GLib.io_add_watch(
            lib.XConnectionNumber(dpy),
            GLib.IO_IN | GLib.IO_ERR | GLib.IO_HUP, self._on_readable)
        log.info("native clipboard owner ready (owner window 0x%x, "
                 "max target %d bytes)", win, self._max_data)
        return True

    def _arm_xfixes(self, dpy, win: int) -> None:
        """Ask the X server to tell us when our ownership is announced.

        Mutter imports the X11 clipboard into Wayland only once IT gets
        this notification, so it is the earliest moment a Wayland-native
        app can possibly see our clip. Without XFixes we simply cannot
        tell (``announced()`` then always answers True).
        """
        c = ctypes
        try:
            xfixes = c.CDLL("libXfixes.so.3")
        except OSError:
            return
        base, error = c.c_int(0), c.c_int(0)
        xfixes.XFixesQueryExtension.argtypes = [c.c_void_p, c.POINTER(c.c_int),
                                                c.POINTER(c.c_int)]
        xfixes.XFixesQueryExtension.restype = c.c_int
        xfixes.XFixesSelectSelectionInput.argtypes = [c.c_void_p, c.c_ulong,
                                                      c.c_ulong, c.c_ulong]
        if xfixes.XFixesQueryExtension(dpy, c.byref(base), c.byref(error)):
            xfixes.XFixesSelectSelectionInput(dpy, win, self._sel_clipboard,
                                              _XFIXES_SET_SELECTION_OWNER)
            self._xfixes_base = base.value

    def stop(self) -> None:
        self._ready = False
        self._data = {}       # no request may be answered for a dying window
        self._order = []
        if self._watch:
            GLib.source_remove(self._watch)
            self._watch = 0
        lib, dpy = self._lib, self._dpy
        if dpy:
            with self._trapping():
                if self._win:
                    # release the selection before the window goes away
                    lib.XSetSelectionOwner(dpy, self._sel_clipboard, 0, 0)
                    lib.XDestroyWindow(dpy, self._win)
                lib.XSync(dpy, 0)
            self._win = 0
            lib.XCloseDisplay(dpy)
        self._lib = None
        self._dpy = None

    @contextmanager
    def _trapping(self):
        """Swallow X errors raised by the requests made inside the block.

        libX11's default error handler exits the process; ours must
        survive a requestor window that disappears mid-request. The X
        server reports an error on the next read, hence the ``XSync``
        *before* the previous handler is put back.
        """
        lib = self._lib
        previous = lib.XSetErrorHandler(_NOOP_ERROR_HANDLER)
        try:
            yield
        finally:
            lib.XSync(self._dpy, 0)
            # XSync (and any round trip) reads whatever is waiting on the
            # socket INTO XLIB'S OWN QUEUE. Those events are already off
            # the socket, so the I/O watch will never fire for them: left
            # here they would sit unserved until some unrelated client
            # happened to send us another event. A compositor's first
            # "give me your targets" request arriving during publish()
            # must not wait for that — serve everything now.
            self._drain()
            lib.XSetErrorHandler(previous)

    # -- event loop --------------------------------------------------------

    def _on_readable(self, _source, condition) -> bool:
        if condition & (GLib.IO_ERR | GLib.IO_HUP):
            log.warning("clipboard owner: X connection lost — "
                        "clipboard publish disabled until restart")
            self._watch = 0
            return False
        with self._trapping():
            self._drain()
        return True

    def _drain(self) -> None:
        """Handle everything already queued on our connection. Returns
        immediately when nothing is pending (never blocks)."""
        if not self._ready:
            return
        lib, dpy = self._lib, self._dpy
        buf = (ctypes.c_long * _XEVENT_LONGS)()
        while lib.XPending(dpy) > 0:
            lib.XNextEvent(dpy, buf)
            kind = ctypes.cast(buf, ctypes.POINTER(ctypes.c_int)).contents.value
            if kind == _SELECTION_REQUEST:
                req = ctypes.cast(buf, ctypes.POINTER(_XSelectionRequestEvent)).contents
                self._serve(req)
            elif kind == _SELECTION_CLEAR:
                if self._data:
                    log.debug("clipboard ownership taken by another client")
                self._data = {}
                self._order = []
                self._announced = False
            elif self._xfixes_base and kind == self._xfixes_base + _XFIXES_SELECTION_NOTIFY:
                note = ctypes.cast(buf, ctypes.POINTER(_XFixesSelectionNotifyEvent)).contents
                if note.owner == self._win:
                    self._announced = True

    # -- public API --------------------------------------------------------

    def owns(self) -> bool:
        """Are we the current owner of the CLIPBOARD selection?"""
        if self._dpy is None:
            return False
        with self._trapping():
            return self._lib.XGetSelectionOwner(self._dpy, self._sel_clipboard) == self._win

    def publish(self, targets) -> bool:
        """Take the CLIPBOARD with ``targets`` — ``(name, bytes)`` pairs,
        offered in that order. ``None`` bytes offer nothing for a name.

        True when the X server made us the owner.
        """
        if self._dpy is None:
            return False
        lib, dpy = self._lib, self._dpy
        data: dict[int, bytes] = {}
        order: list[int] = []
        with self._trapping():
            for name, payload in targets:
                if payload is None:
                    continue
                payload = bytes(payload)
                if len(payload) > self._max_data:
                    log.warning("clipboard target %r too large (%d > %d bytes) — not offered",
                                name, len(payload), self._max_data)
                    continue
                atom = lib.XInternAtom(dpy, name.encode(), 0)
                if atom not in data:
                    order.append(atom)
                data[atom] = payload
            if not data:
                return False
            # Clear anything left over from an EARLIER ownership episode
            # first (e.g. a SelectionClear from when we last lost it), so
            # that everything handled from here on is about this claim.
            self._drain()
            self._announced = False
            lib.XSetSelectionOwner(dpy, self._sel_clipboard, self._win, 0)
            lib.XSync(dpy, 0)
            won = lib.XGetSelectionOwner(dpy, self._sel_clipboard) == self._win
            self._data = data if won else {}
            self._order = order if won else []
            if won:
                self._owned_at = self._server_time()
        if not won:
            log.warning("could not take the CLIPBOARD selection "
                        "(another client keeps it)")
        return won

    def announced(self) -> bool:
        """Has the X server announced our latest ownership?

        Mutter only mirrors the X11 clipboard into Wayland once it gets
        that announcement, so a paste into a Wayland-native app must not
        be fired before it. True when we cannot observe it.
        """
        return self._announced or not self._xfixes_base

    def target_names(self) -> list[str]:
        """What we currently offer (for logs and tests)."""
        if self._dpy is None or not self._data:
            return []
        with self._trapping():
            names = []
            for atom in self._offered():
                # XGetAtomName returns a malloc'd string: keep the raw
                # pointer in a c_void_p and free THAT. (A c_char_p slot
                # turns .value into a Python bytes copy — freeing it is
                # free() on a GIL buffer and aborts the process.)
                ptr = ctypes.c_void_p(self._lib.XGetAtomName(self._dpy, atom))
                if not ptr.value:
                    names.append(str(atom))
                    continue
                try:
                    text = ctypes.cast(ptr, ctypes.c_char_p).value
                    names.append(text.decode() if text else str(atom))
                finally:
                    self._lib.XFree(ptr)
        return names

    # -- request serving ---------------------------------------------------

    def _server_time(self) -> int:
        """X server timestamp of our ownership (answered to TIMESTAMP)."""
        lib, dpy = self._lib, self._dpy
        lib.XChangeProperty(dpy, self._win, self._a_ping, _XA_INTEGER, 8,
                            _PROP_MODE_REPLACE, b"\0", 1)
        lib.XSync(dpy, 0)
        buf = (ctypes.c_long * _XEVENT_LONGS)()
        if lib.XCheckWindowEvent(dpy, self._win, _PROPERTY_CHANGE_MASK, buf):
            return int(ctypes.cast(buf, ctypes.POINTER(_XPropertyEvent)).contents.time)
        return 0

    def _offered(self) -> list[int]:
        return [self._a_targets, self._a_timestamp, self._a_multiple,
                self._a_save_targets, *self._order]

    def _serve(self, req) -> None:
        if req.selection != self._sel_clipboard or not self._data:
            return  # not ours (any more): let the request time out
        if req.target == self._a_multiple:
            prop = self._answer_multiple(req)
        else:
            # Obsolete clients pass property None and expect the target
            # atom to be used as the property name.
            prop = self._answer(req.requestor, req.target,
                                req.property or req.target)
        self._notify(req.requestor, req.selection, req.target,
                     prop if prop else 0, req.time)

    def _answer(self, requestor: int, target: int, prop: int):
        """Write ``target``'s value to ``prop`` on ``requestor``.
        Returns the property set, or 0 to refuse."""
        lib, dpy = self._lib, self._dpy
        if target == self._a_targets:
            atoms = self._offered()
            lib.XChangeProperty(dpy, requestor, prop, _XA_ATOM, 32,
                                _PROP_MODE_REPLACE, (ctypes.c_ulong * len(atoms))(*atoms),
                                len(atoms))
            return prop
        if target == self._a_timestamp:
            lib.XChangeProperty(dpy, requestor, prop, _XA_INTEGER, 32,
                                _PROP_MODE_REPLACE,
                                (ctypes.c_ulong * 1)(self._owned_at), 1)
            return prop
        if target in (self._a_delete, self._a_save_targets):
            return prop  # nothing to delete or save: accept
        payload = self._data.get(target)
        if payload is None:
            return 0  # not offered
        lib.XChangeProperty(dpy, requestor, prop, target, 8,
                            _PROP_MODE_REPLACE, ctypes.c_char_p(payload), len(payload))
        self.requests_served += 1
        return prop

    def _answer_multiple(self, req) -> int:
        """ICCCM MULTIPLE: the requestor lists target/property atom pairs
        in the request property; each is answered in place."""
        lib, dpy = self._lib, self._dpy
        actual = ctypes.c_ulong(0)
        fmt = ctypes.c_int(0)
        nitems = ctypes.c_ulong(0)
        after = ctypes.c_ulong(0)
        data = ctypes.c_void_p()
        # AnyPropertyType: ICCCM says the pairs property has type
        # ATOM_PAIR, but asking for a specific type here refuses every
        # MULTIPLE request from real clients.
        st = lib.XGetWindowProperty(
            dpy, req.requestor, req.property, 0, 4096, 0, 0,
            ctypes.byref(actual), ctypes.byref(fmt), ctypes.byref(nitems),
            ctypes.byref(after), ctypes.byref(data))
        if st != 0 or fmt.value != 32 or not nitems.value or not data.value:
            if data.value:
                lib.XFree(data.value)
            return 0
        try:
            items = (ctypes.c_ulong * nitems.value).from_address(data.value)
            pairs = [int(v) for v in items]
        finally:
            lib.XFree(data.value)
        for i in range(0, len(pairs) - 1, 2):
            target, prop = pairs[i], pairs[i + 1]
            if not prop:
                continue
            if not self._answer(req.requestor, target, prop):
                pairs[i + 1] = 0  # ICCCM: unsupported pairs are struck out
        lib.XChangeProperty(dpy, req.requestor, req.property, self._a_atom_pair, 32,
                            _PROP_MODE_REPLACE, (ctypes.c_ulong * len(pairs))(*pairs),
                            len(pairs))
        return req.property

    def _notify(self, requestor, selection, target, prop, time_) -> None:
        lib, dpy = self._lib, self._dpy
        buf = (ctypes.c_long * _XEVENT_LONGS)()
        ev = ctypes.cast(buf, ctypes.POINTER(_XSelectionEvent)).contents
        ev.type = _SELECTION_NOTIFY
        ev.serial = 0
        ev.send_event = 1
        ev.display = dpy
        ev.requestor = requestor
        ev.selection = selection
        ev.target = target
        ev.property = prop
        ev.time = time_
        lib.XSendEvent(dpy, requestor, 0, 0, buf)
        lib.XFlush(dpy)
