"""Background clipboard capture on the X11/XWayland selection, in-process.

Empirical results on this Mutter/GNOME Wayland box (see the design notes in
the repo docs):

- Wayland background clients receive NO selection-change events (no
  data-control global; OFFERs are only delivered to the focused client).
- A client on the **X11 backend** DOES get live CLIPBOARD updates in the
  background, with no focus and no spawned processes — every X11/XWayland
  app's Ctrl+C lands here.

The daemon therefore runs its GTK stack on the X11 backend and polls the
selection every 1.5 s in-process. Each poll reads every representation
we understand — plain text, rich text (``text/html``), images and
file/folder lists (``text/uri-list``) — so what the user copied is
stored the way the source offered it. Polling is cheap: each read is one
X property transfer of the current value; the history store dedupes by
content hash, so an unchanged clipboard costs one read + one compare.

Wayland-native copy sources reach the same X11 selection through
Xwayland's selection bridge, which exposes their MIME types (including
``text/uri-list``) as X targets.

Screenshot capture (whole screen -> history) is a separate concern and
lives in ``screenshot.py``.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from typing import Callable, Optional

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

log = logging.getLogger(__name__)

POLL_INTERVAL_S = 1.5
# poll_once() runs nested main-loop iterations, i.e. it blocks the GTK main
# thread. Keep this short: a slow selection owner must not stall D-Bus
# actions (Super+V) or panel refreshes for seconds. A normal X property
# transfer settles in well under 100 ms.
READ_TIMEOUT_S = 0.5
MAX_TEXT_CHARS = 1_000_000


class ClipPoller:
    """Polls the X11 CLIPBOARD every POLL_INTERVAL_S on the GTK main thread.

    The daemon constructs it during startup; ``start()`` must run on the
    main thread (the GLib timeout source lives on the default context).
    One tick reads every representation we understand and calls
    ``on_change(text, image_png, uris, html)`` when the value is new:

    * ``text``   — plain text (``UTF8_STRING`` / ``text/plain``)
    * ``image_png`` — an image, encoded as PNG
    * ``uris``   — copied files/folders, as native ``text/uri-list`` URIs
    * ``html``   — the rich-text flavour, when the source offers ``text/html``

    All are optional (``None``) except that at least one is set. When
    several are present at once the callback reports them together and
    the store decides what the clip *is*: a file selection stays a URI
    item (never a text item holding path strings), rich text keeps both
    flavours, an image wins over text (Windows behaviour).
    """

    # How many URIs / characters one clip may carry.
    MAX_URIS = 256

    def __init__(self,
                 on_change: Callable[[Optional[str], Optional[bytes],
                                      Optional[list], Optional[str]], None],
                 interval_s: float = POLL_INTERVAL_S,
                 is_self_owned: Optional[Callable[[], bool]] = None) -> None:
        self._on_change = on_change
        self._interval_ms = int(interval_s * 1000)
        # True while the app itself owns the clipboard (after a paste):
        # that is not a new copy and must not be captured.
        self._is_self_owned = is_self_owned
        self._offscreen: Optional[Gtk.Widget] = None
        self._clip: Optional[Gtk.Clipboard] = None
        self._last_key: tuple = ()
        self._lock = threading.Lock()
        self._pending: dict = {}
        self._answers = 0
        self._html_target = Gdk.Atom.intern("text/html", False)
        self._last_poll = 0.0

    # -- lifecycle ------------------------------------------------------

    def start(self, poll: bool = True) -> bool:
        """Open the clipboard connection. Returns False if the X11 display
        is gone; the daemon should keep running with capture disabled in
        that case.

        ``poll`` also arms the periodic loop; with False the clipboard is
        only read when ``poll_once()`` is called (the panel-open read, tests).
        """
        with self._lock:
            if self._clip is not None:
                return True
            # A GTK OffscreenWindow only works once X is up; at the very
            # first boot the display may still be missing, so fail honestly
            # rather than arm a poller that reads nothing.
            if Gdk.Display.get_default() is None:
                log.info("clipboard poller not started: no X display yet")
                return False
            off = Gtk.OffscreenWindow()
            off.show_all()  # "mapped" enough for the selection protocol
            self._offscreen = off
            self._clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        if poll:
            GLib.timeout_add(self._interval_ms, self._tick)
        log.info("in-process X11 clipboard poller started (%s)",
                 f"{self._interval_ms / 1000}s interval" if poll else "on demand")
        return True

    def stop(self) -> None:
        with self._lock:
            self._clip = None
            self._offscreen = None

    # -- the poll -------------------------------------------------------

    def _tick(self) -> bool:
        self.poll_once()
        return True

    def poll_once(self) -> bool:
        """Read every representation now; deliver on_change() if the
        value changed.

        Runs nested main-context iterations until *all* issued requests
        have answered or the read times out. Returns True when a new
        value was delivered.

        Waiting for every answer matters: a multi-target clipboard
        (files + path text, plain + rich text) answers its targets in no
        particular order, so stopping at the first one would store a
        partial copy of what the user copied.
        """
        with self._lock:
            clip = self._clip
        if clip is None:
            return False
        if self._is_self_owned is not None:
            try:
                mine = self._is_self_owned()
            except Exception:  # noqa: BLE001 — a check must never stop capture
                mine = False
            if mine:
                # Our own publish: nothing new to capture. Forget the last
                # key so the next foreign value counts as a change even if
                # it repeats what was there before.
                self._last_key = ()
                return False

        self._pending = {"text": None, "img": None, "uris": None, "html": None}
        self._answers = 0

        def answered() -> None:
            self._answers += 1

        def on_text(_c, text, _u):
            if text:
                text = text[:MAX_TEXT_CHARS]
            self._pending["text"] = text or None
            answered()

        def on_img(_c, pb: GdkPixbuf.Pixbuf | None, _u):
            if pb is not None:
                try:
                    ok, buf = pb.save_to_bufferv("png", None, None)
                except Exception:  # noqa: BLE001
                    log.debug("png encode failed", exc_info=True)
                else:
                    if ok:
                        self._pending["img"] = bytes(buf)
            answered()

        def on_uris(_c, uris, _u):
            if uris:
                self._pending["uris"] = [str(u) for u in uris][:self.MAX_URIS]
            answered()

        def on_html(_c, sel, _u):
            html = None
            if sel is not None and sel.get_length() > 0:
                # get_text() decodes any text/* target; fall back to the
                # raw bytes for odd charsets. Asking for the data of an
                # empty (unsupported) target trips a GLib assertion, so
                # check the length first.
                html = sel.get_text()
                if not html:
                    raw = sel.get_data()
                    if raw:
                        html = bytes(raw).decode("utf-8", "replace")
            if html:
                html = html[:MAX_TEXT_CHARS]
            self._pending["html"] = html or None
            answered()

        clip.request_text(on_text, None)
        clip.request_image(on_img, None)
        clip.request_uris(on_uris, None)
        clip.request_contents(self._html_target, on_html, None)

        ctx = GLib.MainContext.default()
        deadline = time.monotonic() + READ_TIMEOUT_S
        while self._answers < 4 and time.monotonic() < deadline:
            if ctx.iteration(False):
                continue
            time.sleep(0.002)
        if self._answers < 4:
            # An unsupported target still answers (with nothing); only a
            # frozen selection owner leaves requests hanging.
            log.debug("clipboard read: %d/4 answers in %.1fs",
                      self._answers, READ_TIMEOUT_S)

        text = self._pending.get("text")
        image = self._pending.get("img")
        uris = self._pending.get("uris")
        html = self._pending.get("html")

        key = self._value_key(text, image, uris, html)
        if key == self._last_key:
            return False
        self._last_key = key
        self._last_poll = time.monotonic()

        if not (text or image or uris):
            return False
        try:
            self._on_change(text, image, uris, html)
        except Exception:  # noqa: BLE001
            log.exception("on_change callback failed")
            self._last_key = ()  # retry next tick
            return False
        return True

    @staticmethod
    def _value_key(text, image, uris, html) -> tuple:
        """Identity of the clipboard value for change detection."""
        return (
            text,
            hashlib.sha256(image).hexdigest() if image else None,
            tuple(uris) if uris else None,
            html,
        )
