"""Focus bookkeeping for the paste: where will the keystrokes land?

Model (verified on this GNOME/mutter Wayland session with Xwayland)
-------------------------------------------------------------------
* The daemon's GTK stack runs on the X11 backend, so the panel is a real
  X11 client window. Mutter maintains the EWMH properties on the
  Xwayland root: ``_NET_ACTIVE_WINDOW`` (the focused X11 client) and
  ``_NET_CLIENT_LIST`` (the managed X11 clients).
* X11 clients — the panel included — are visible there. Wayland-native
  apps are NOT: while one of them has focus, ``_NET_ACTIVE_WINDOW``
  points at mutter's own leader window and nothing identifies the app.
  No client can focus such a window from outside, and none needs to:
  the compositor itself hands keyboard focus back to the window it took
  it from as soon as our panel unmaps.

So this module does not move focus around. It makes the paste
deterministic:

1. remember what had focus right before the panel opened — an X11
   client id, or "unknown" when it was a Wayland-native app;
2. after the panel hides, report truthfully whether keyboard focus is
   still on one of OUR windows (never inject then), has reached an X11
   client, or is on an unmanaged window (a Wayland-native app: normal);
3. as a last resort, ask the WM to bring a remembered X11 target back
   when focus was lost instead of returned — an EWMH
   ``_NET_ACTIVE_WINDOW`` client message, the same request
   ``xdotool windowactivate`` sends.

Every call is a cheap synchronous root-property read on the main thread
(microseconds each). No background thread and no global X error
handler: nothing here can raise an X error, so libX11's default handler
— the one GTK relies on — is left untouched.
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading

log = logging.getLogger(__name__)

_XA_FORMAT_32 = 32
_CLIENT_MESSAGE = 33
_SOURCE_PAGER = 2  # EWMH: "pager or other client tool"
_SUBSTRUCTURE_MASKS = (1 << 19) | (1 << 20)  # Notify | Redirect


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", ctypes.c_long * 5),
    ]


# sizeof(XEvent): a union of 24 longs.
_XEVENT_LONGLONGS = 24


class WindowFocus:
    """Reads the X server's focus state; never grabs focus on its own."""

    OURS = "ours"      # one of this process's windows has keyboard focus
    CLIENT = "client"  # a managed X11 client window has focus
    OTHER = "other"    # no X11 client has focus (Wayland-native app, desktop…)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lib = None
        self._dpy = None
        self._root = 0
        self._atom_active = 0
        self._atom_clients = 0
        self._atom_pid = 0
        self._panel_wins: set[int] = set()
        self._target = 0

    # -- lifecycle ---------------------------------------------------------

    @property
    def available(self) -> bool:
        with self._lock:
            return self._dpy is not None

    def start(self) -> bool:
        """Open our own X connection. False when there is no display.

        Safe to call more than once.
        """
        with self._lock:
            if self._dpy is not None:
                return True
            try:
                lib = ctypes.CDLL("libX11.so.6")
            except OSError as exc:
                log.warning("focus tracker: libX11 unavailable (%s)", exc)
                return False
            lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
            lib.XOpenDisplay.restype = ctypes.c_void_p
            lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            lib.XDefaultRootWindow.restype = ctypes.c_ulong
            lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            lib.XInternAtom.restype = ctypes.c_ulong
            # 12-arg order: dpy, window, property, long_offset, long_length,
            # delete, req_type, actual_type*, actual_format*(int*),
            # nitems*(ulong*), bytes_after*(ulong*), prop_return**(void**).
            # prop_return MUST be a raw pointer slot: typed as char** the
            # value comes back as a Python bytes copy, and XFree() on that
            # is free() on a GIL-owned buffer — "free(): invalid pointer"
            # and SIGABRT for the whole daemon.
            lib.XGetWindowProperty.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                ctypes.c_long, ctypes.c_long, ctypes.c_int,
                ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_void_p)]
            lib.XGetWindowProperty.restype = ctypes.c_int
            lib.XFree.argtypes = [ctypes.c_void_p]
            lib.XSendEvent.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                       ctypes.c_int, ctypes.c_long, ctypes.c_void_p]
            lib.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
            lib.XCloseDisplay.argtypes = [ctypes.c_void_p]

            dpy = lib.XOpenDisplay(None)
            if not dpy:
                log.warning("focus tracker: no X display — paste focus "
                            "checks disabled")
                return False
            self._lib = lib
            self._dpy = dpy
            self._root = lib.XDefaultRootWindow(dpy)
            self._atom_active = lib.XInternAtom(dpy, b"_NET_ACTIVE_WINDOW", 0)
            self._atom_clients = lib.XInternAtom(dpy, b"_NET_CLIENT_LIST", 0)
            self._atom_pid = lib.XInternAtom(dpy, b"_NET_WM_PID", 0)
            log.info("focus tracker ready (root 0x%x)", self._root)
            return True

    def stop(self) -> None:
        with self._lock:
            if self._dpy:
                self._lib.XCloseDisplay(self._dpy)
            self._lib = None
            self._dpy = None

    def add_panel_window(self, native_id) -> None:
        """Register an X11 window that belongs to our own UI."""
        if native_id:
            with self._lock:
                self._panel_wins.add(int(native_id))

    # -- raw reads (lock already held) -------------------------------------

    def _read_cardinals(self, win: int, atom: int, want: int) -> list[int]:
        """32-bit property values as a list (empty when unset)."""
        actual = ctypes.c_ulong(0)
        fmt = ctypes.c_int(0)
        nitems = ctypes.c_ulong(0)
        after = ctypes.c_ulong(0)
        data = ctypes.c_void_p()
        st = self._lib.XGetWindowProperty(
            self._dpy, win, atom, 0, want, 0, 0,  # AnyPropertyType
            ctypes.byref(actual), ctypes.byref(fmt), ctypes.byref(nitems),
            ctypes.byref(after), ctypes.byref(data))
        if st != 0 or not nitems.value or not data.value or fmt.value != _XA_FORMAT_32:
            if data.value:
                self._lib.XFree(data.value)
            return []
        try:
            # Xlib pads 32-bit items to a long; read one long per item.
            items = (ctypes.c_ulong * nitems.value).from_address(data.value)
            return [int(v) & 0xFFFFFFFF for v in items]
        finally:
            self._lib.XFree(data.value)

    def _active(self) -> int:
        vals = self._read_cardinals(self._root, self._atom_active, 1)
        return vals[0] if vals else 0

    def _client_list(self) -> list[int]:
        return self._read_cardinals(self._root, self._atom_clients, 4096)

    def _pid_of(self, win: int) -> int:
        vals = self._read_cardinals(win, self._atom_pid, 1)
        return vals[0] if vals else 0

    def _is_ours(self, win: int) -> bool:
        if win in self._panel_wins:
            return True
        # Any other toplevel of this process (a dialog, a popover's
        # extra window) — never type into those either.
        try:
            return self._pid_of(win) == os.getpid()
        except Exception:  # noqa: BLE001 — a vanished window must not raise
            return True

    # -- public API --------------------------------------------------------

    def active_window(self) -> int:
        """Focused X11 window right now (0 when unknown/unmanaged)."""
        with self._lock:
            if self._dpy is None:
                return 0
            return self._active()

    def classify(self, win: int | None = None) -> str:
        """Where keyboard focus is, as far as the X server can tell."""
        with self._lock:
            if self._dpy is None:
                return self.OTHER
            if win is None:
                win = self._active()
            if not win or win == self._root:
                return self.OTHER
            if self._is_ours(win):
                return self.OURS
            return self.CLIENT if win in self._client_list() else self.OTHER

    def remember_target(self) -> int:
        """Call right before the panel is shown: records the X11 client
        the user was working in (0 = a Wayland-native app / unknown).

        Keeps the previous target when one of our own windows has focus
        (e.g. the Preferences dialog closing) — that is not a real
        target change.
        """
        with self._lock:
            if self._dpy is None:
                self._target = 0
                return 0
            win = self._active()
            if win and win != self._root and not self._is_ours(win):
                self._target = win if win in self._client_list() else 0
            return self._target

    def target(self) -> int:
        """The X11 client that had focus when the panel opened (0 unknown)."""
        with self._lock:
            return self._target

    def activate(self, win: int) -> bool:
        """Ask the WM to give focus to an X11 client window (EWMH
        ``_NET_ACTIVE_WINDOW`` client message, source = pager).

        True means the request was sent, not that the WM honoured it —
        callers re-check ``active_window()`` afterwards.
        """
        with self._lock:
            if self._dpy is None or not win:
                return False
            buf = (ctypes.c_long * _XEVENT_LONGLONGS)()
            ev = ctypes.cast(buf, ctypes.POINTER(_XClientMessageEvent)).contents
            ev.type = _CLIENT_MESSAGE
            ev.serial = 0
            ev.send_event = 1
            ev.display = self._dpy
            ev.window = self._root
            ev.message_type = self._atom_active
            ev.format = 32
            ev.data[0] = _SOURCE_PAGER
            ev.data[1] = 0  # CurrentTime
            ev.data[2] = 0  # requesting window (none)
            self._lib.XSendEvent(self._dpy, self._root, 0,
                                 _SUBSTRUCTURE_MASKS, buf)
            self._lib.XSync(self._dpy, 0)
            return True
