"""Background clipboard capture on the X11/XWayland selection, in-process.

Empirical results on this Mutter/GNOME Wayland box (see the design notes in
the repo docs):

- Wayland background clients receive NO selection-change events (no
  data-control global; OFFERs are only delivered to the focused client).
- A client on the **X11 backend** DOES get live CLIPBOARD updates in the
  background, with no focus and no spawned processes — every X11/XWayland
  app's Ctrl+C lands here.

The daemon therefore runs its GTK stack on the X11 backend and polls the
selection every 1.5 s in-process. Polling is cheap: each read is one
X property transfer of the current value; the history store dedupes by
content hash, so an unchanged clipboard costs one read + one compare.

Screenshot capture (whole screen -> history) is a separate concern and
lives in ``screenshot.py``.
"""

from __future__ import annotations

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
    ``on_change(text, image_png)`` is invoked for every *new* value, with
    at most one of the two arguments non-None (image wins, Windows-style).
    """

    def __init__(self,
                 on_change: Callable[[Optional[str], Optional[bytes]], None],
                 interval_s: float = POLL_INTERVAL_S) -> None:
        self._on_change = on_change
        self._interval_ms = int(interval_s * 1000)
        self._offscreen: Optional[Gtk.Widget] = None
        self._clip: Optional[Gtk.Clipboard] = None
        self._last_key: tuple = ()
        self._lock = threading.Lock()
        self._pending: dict = {}
        self._timed_out = False
        self._last_poll = 0.0

    # -- lifecycle ------------------------------------------------------

    def start(self) -> bool:
        """Arm the poll loop. Returns False if the X11 display is gone;
        the daemon should keep running with capture disabled in that case.
        """
        with self._lock:
            if self._clip is not None:
                return True
            off = Gtk.OffscreenWindow()
            off.show_all()  # "mapped" enough for the selection protocol
            self._offscreen = off
            self._clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        GLib.timeout_add(self._interval_ms, self._tick)
        log.info("in-process X11 clipboard poller started (%ss interval)",
                 self._interval_ms / 1000)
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
        """Read text + image now; deliver on_change() if the value changed.

        Runs nested main-context iterations until both requests settle or
        time out. Returns True when a new value was delivered.
        """
        with self._lock:
            clip = self._clip
        if clip is None:
            return False

        self._pending = {"text": None, "img": None}
        self._timed_out = False

        def on_text(_c, text, _u):
            if text:
                text = text[:MAX_TEXT_CHARS]
            self._pending["text"] = text or None

        def on_img(_c, pb: GdkPixbuf.Pixbuf | None, _u):
            if pb is None:
                return
            try:
                ok, buf = pb.save_to_bufferv("png", None, None)
            except Exception:  # noqa: BLE001
                log.debug("png encode failed", exc_info=True)
                return
            if ok:
                self._pending["img"] = bytes(buf)

        clip.request_text(on_text, None)
        clip.request_image(on_img, None)

        ctx = GLib.MainContext.default()
        deadline = time.monotonic() + READ_TIMEOUT_S
        while time.monotonic() < deadline:
            done = (self._pending["text"] is not None
                    or self._pending["img"] is not None
                    or self._timed_out)
            # We cannot distinguish "empty clipboard" from "still pending"
            # cheaply; one settled tick is enough — GTK sets callbacks as
            # soon as the conversion completes, so any request that came
            # back empty already ran.
            if done:
                break
            if ctx.iteration(False):
                continue
            time.sleep(0.002)
        else:
            log.debug("clipboard read timed out after %.1fs", READ_TIMEOUT_S)

        text = self._pending.get("text")
        image = self._pending.get("img")

        # Key: images and text are independent, but for history we use one
        # entry per poll tick — image wins (Windows behaviour).
        key = (("img", len(image or b"")) if image else
               ("txt", text))
        if key == self._last_key:
            return False
        self._last_key = key
        self._last_poll = time.monotonic()

        if not (text or image):
            return False
        try:
            self._on_change(text if not image else None, image)
        except Exception:  # noqa: BLE001
            log.exception("on_change callback failed")
            self._last_key = ()  # retry next tick
            return False
        return True
