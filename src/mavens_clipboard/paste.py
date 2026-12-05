"""Clipboard activation: Windows-style paste.

When an item is picked in the panel, Mavens Clipboard:

* **text** — types the text character-by-character with ydotool into
  whatever app is focused. This is exactly what Windows does: if the
  target has a selection, it gets replaced by the typed text; if it has
  a caret, the text is inserted at the caret. Characters the keyboard
  layout cannot produce (CJK, accents, …) make the whole value arrive
  via Ctrl+V instead, so nothing is dropped. The item is *also*
  published to the X11 + Wayland clipboards so apps that don't accept
  typed input (or that need Ctrl+V semantics) can still get it.
* **image** — publishes to the X11 CLIPBOARD (in-process, zero spawns)
  and the Wayland clipboard (persistent helper), then injects Ctrl+V —
  the only way to deliver image data into a foreign app.

``PasteInjector`` spawns ydotool as a one-shot command; the clipboard
write-back never spawns anything.
"""

from __future__ import annotations

import logging
import os
import subprocess
import tempfile

log = logging.getLogger(__name__)

_TYPE_KEY_DELAY_MS = 2     # between keys — snappy (default 20 is too slow)
_TYPE_HOLD_MS = 2          # per key press


class PasteInjector:
    """Key/text injector using ydotool against the root-level daemon socket."""

    KEY_CTRL = 29
    KEY_V = 47

    def __init__(self, auto_paste: bool) -> None:
        self.auto_paste = auto_paste
        self._socket = os.environ.get("YDOTOOL_SOCKET", "/run/ydotool_socket")
        self._ydotool_ok = self._probe()

    def _probe(self) -> bool:
        """Check the ydotool daemon is reachable; remember the result.

        Deliberately injects NO keys: a probe that presses a real key
        (even "harmless" ones) shows up in the focused app — and a
        crash-looping service would re-inject it on every restart.
        Probing the Unix socket directly is enough: if the ydotoold
        daemon owns it, injection will work.
        """
        if not os.path.exists(self._socket):
            log.info("ydotool socket %s not found — copy-only mode", self._socket)
            return False
        try:
            import socket as _socket

            # ydotoold listens on a Unix DATAGRAM socket; connect() just
            # sets the destination, it transmits nothing.
            s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_DGRAM)
            try:
                s.connect(self._socket)
                return True
            finally:
                s.close()
        except OSError:
            log.info("ydotool daemon unreachable on %s — copy-only mode",
                     self._socket)
            return False

    def _run(self, *args: str) -> bool:
        env = dict(os.environ, YDOTOOL_SOCKET=self._socket)
        try:
            subprocess.run(["ydotool", *args], env=env,
                           timeout=3, check=True, capture_output=True)
            return True
        except (OSError, subprocess.CalledProcessError,
                subprocess.TimeoutExpired) as exc:
            log.warning("ydotool %s failed (%s)", " ".join(args[:1]), exc)
            return False

    def inject_ctrl_v(self) -> bool:
        if not self._ydotool_ok or not self.auto_paste:
            return False
        ok = self._run("key", f"{self.KEY_CTRL}:1",
                       f"{self.KEY_V}:1",
                       f"{self.KEY_V}:0",
                       f"{self.KEY_CTRL}:0")
        # ydotool only tracks a key's "pressed" state *within* one
        # invocation. If this command is interrupted (e.g. a subprocess
        # timeout that kills it between the Ctrl-down and the Ctrl-up),
        # the uinput device is left with the Ctrl modifier physically held
        # — and then *every* later keystroke arrives Ctrl-modified. That
        # looks exactly like a key "auto-pressing itself", and it only
        # clears on a reboot. A safety Ctrl-release after every injection
        # makes that impossible.
        self._run("key", f"{self.KEY_CTRL}:0")
        return ok

    @staticmethod
    def _typeable(text: str) -> bool:
        """Can ydotool type this text? It maps each character to a key
        through XKB; anything not in the keyboard map (CJK, symbols,
        most accents on a US layout) is silently dropped. Printable
        ASCII is always mappable, so that is the safe typing set."""
        return all(ord(c) < 128 for c in text)

    def paste_text(self, text: str) -> bool:
        """Windows-style text paste into the focused app.

        ASCII-only text is typed character-by-character: real key
        events that replace any selection and insert at the caret, and
        they even reach apps that don't handle Ctrl+V. Text containing
        unmappable characters falls back to Ctrl+V against the
        clipboard we just filled, so Unicode arrives intact instead of
        being dropped mid-string.
        """
        if not self._ydotool_ok or not self.auto_paste or not text:
            return False
        if self._typeable(text) and self.type_text(text):
            return True
        return self.inject_ctrl_v()

    def type_text(self, text: str) -> bool:
        """Type text into the focused app (replaces any selection, like
        Windows Ctrl+V does). The text goes through ydotool's ``-f``
        file mode so shell-special characters are passed verbatim."""
        if not self._ydotool_ok or not self.auto_paste or not text:
            return False
        env = dict(os.environ, YDOTOOL_SOCKET=self._socket)
        # NamedTemporaryFile: .name is a real path ydotool can read.
        # (TemporaryFile's .name is an int fd, which would crash Popen.)
        fh = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False,
                                         prefix=".mavens-type-")
        try:
            fh.write(text)
            fh.close()
            path = fh.name
            try:
                subprocess.run(
                    ["ydotool", "type",
                     f"-d", str(_TYPE_KEY_DELAY_MS),
                     f"-H", str(_TYPE_HOLD_MS),
                     f"-f", path],
                    env=env, timeout=30, check=True, capture_output=True)
            except subprocess.TimeoutExpired:
                # A kill mid-typing can leave the uinput device with the
                # last-typed key physically HELD — the kernel then reports
                # a stuck key and every later keystroke behaves wrong.
                # Key-up events for keys that are *not* held are no-ops,
                # so flushing a full set of releases is safe and
                # guarantees nothing stays down.
                self._run("key", *[f"{k}:0" for k in range(0, 128)])
                log.warning("ydotool type timed out — flushed stuck keys")
            except (OSError, subprocess.CalledProcessError) as exc:
                log.warning("ydotool type failed (%s)", exc)
                return False
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        return True


class ClipboardWriter:
    """In-process X11 CLIPBOARD write-back (no process spawns).

    Constructed on the GTK main thread; ``write_text`` / ``write_image``
    re-publish our stored value to the selection so the focused app can
    paste it, then the injector (if enabled) hits Ctrl+V.
    """

    def __init__(self, injector: PasteInjector) -> None:
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        from gi.repository import Gdk, Gtk

        self._Gtk = Gtk
        self._Gdk = Gdk
        self._injector = injector
        self._offscreen = None
        self._clip = None
        self._last_pixbuf = None

    def _ensure(self):
        if self._clip is None:
            self._offscreen = self._Gtk.OffscreenWindow()
            self._offscreen.show_all()
            self._clip = self._Gtk.Clipboard.get(self._Gdk.SELECTION_CLIPBOARD)
        return self._clip

    def write_text(self, text: str) -> bool:
        """Windows-style text paste: type the characters into the focused
        app (replacing any selection / inserting at the caret) and keep
        the value on the X11 CLIPBOARD so clipboard-based apps see it
        too. Unicode that the keyboard map can't type arrives via
        Ctrl+V instead."""
        clip = self._ensure()
        ok = True
        try:
            clip.set_text(text, -1)
        except Exception:  # noqa: BLE001
            log.warning("set_text failed", exc_info=True)
            ok = False
        self._injector.paste_text(text)
        return ok

    def write_image(self, png: bytes) -> bool:
        import gi
        from gi.repository import GdkPixbuf

        loader = GdkPixbuf.PixbufLoader()
        try:
            loader.write(png)
            loader.close()
        except Exception:  # noqa: BLE001
            log.warning("corrupt png blob, write-back skipped")
            return self._injector.inject_ctrl_v()
        pb = loader.get_pixbuf()
        if pb is None:
            return self._injector.inject_ctrl_v()
        clip = self._ensure()
        self._last_pixbuf = pb  # keep alive: set_pixbuf is demand-based
        try:
            clip.set_pixbuf(pb)
            ok = True
        except Exception:  # noqa: BLE001
            log.warning("set_pixbuf failed", exc_info=True)
            ok = False
        return self._injector.inject_ctrl_v() and ok

    def publish_image(self, png: bytes) -> bool:
        """Put the image on the X11 CLIPBOARD (in-process, persistent owner).

        No key injection here — the caller decides *when* to hit Ctrl+V,
        which matters: the selection must settle before the target app
        fetches it.
        """
        import gi
        from gi.repository import GdkPixbuf

        loader = GdkPixbuf.PixbufLoader()
        try:
            loader.write(png)
            loader.close()
        except Exception:  # noqa: BLE001
            log.warning("corrupt png blob, write-back skipped")
            return False
        pb = loader.get_pixbuf()
        if pb is None:
            return False
        clip = self._ensure()
        self._last_pixbuf = pb  # keep alive: set_pixbuf is demand-based
        try:
            clip.set_pixbuf(pb)
            return True
        except Exception:  # noqa: BLE001
            log.warning("set_pixbuf failed", exc_info=True)
            return False

    def paste_now(self) -> bool:
        return self._injector.inject_ctrl_v()
