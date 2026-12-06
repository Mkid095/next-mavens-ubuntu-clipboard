"""Clipboard activation: a genuine, Windows-style paste.

When an item is picked in the panel, Mavens Clipboard does what Ctrl+V
does on Windows — put the content on the clipboard, then trigger the
target app's own paste command.

The content is published as a **native, multi-target X11 CLIPBOARD
owner** (``x11clip``): one ownership that offers every representation the
target app might ask for. Mutter mirrors the X11 CLIPBOARD into the
Wayland clipboard, so Wayland-native apps and X11 apps alike paste from
it. Then a single Ctrl+V follows. The target app replaces its selection
or inserts at the caret exactly as if the user had pressed paste —
because that is what happened.

* **text** (plain or rich) — ``UTF8_STRING`` / ``text/plain``, plus
  ``text/html`` when the source offered rich text.
* **image** — ``image/png``: pixel data can only be delivered through a
  real paste.
* **files/folders** — ``x-special/gnome-copied-files`` / ``text/uri-list``,
  so a file manager pastes the files themselves while a text field gets
  the paths.

Nothing is ever *typed*: characters faked through the keyboard can be
dropped mid-flight, fire autocomplete, send a half-written chat message
or run a command in a terminal. One paste keystroke cannot.

Two rules make it safe:

* keys are only injected once the panel is hidden and keyboard focus has
  demonstrably left our own windows (``focus.WindowFocus``);
* every injection is followed by a key-release flush, so an interrupted
  ``ydotool`` can never leave a modifier physically held in the kernel.

``PasteInjector`` spawns ydotool as a one-shot command; the clipboard
write-back never spawns anything.
"""

from __future__ import annotations

import logging
import os
import subprocess
from urllib.parse import unquote, urlparse

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402

from .focus import WindowFocus  # noqa: E402
from .x11clip import X11ClipboardOwner  # noqa: E402

log = logging.getLogger(__name__)


class PasteInjector:
    """Key injector using ydotool against the root-level daemon socket."""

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
        """Press Ctrl+V in whatever app has keyboard focus.

        The whole point of the clipboard manager is that this lands in
        the app the user was working in; the caller is responsible for
        having hidden the panel and verified focus moved off our windows
        first. Returns False (and presses nothing) when auto-paste is
        off or ydotool is unavailable — the item is still on the
        clipboard for a manual Ctrl+V.
        """
        if not self._ydotool_ok or not self.auto_paste:
            return False
        ok = self._run("key", f"{self.KEY_CTRL}:1",
                       f"{self.KEY_V}:1",
                       f"{self.KEY_V}:0",
                       f"{self.KEY_CTRL}:0")
        self.release_keys()
        return ok

    def release_keys(self) -> None:
        """Safety flush after every injection.

        ydotool only tracks a key's "pressed" state *within* one
        invocation. If that command is interrupted (e.g. a subprocess
        timeout that kills it between the Ctrl-down and the Ctrl-up),
        the uinput device is left with the key physically HELD — and
        then *every* later keystroke arrives Ctrl-modified. That looks
        exactly like a key "auto-pressing itself", and it only clears on
        a reboot. Key-up events for keys that are not held are no-ops,
        so releasing them is always safe and guarantees nothing stays
        down.
        """
        self._run("key", f"{self.KEY_CTRL}:0", f"{self.KEY_V}:0")
class ClipboardWriter:
    """Publishes a clip as the native, multi-target X11 CLIPBOARD owner.

    Each kind is offered the way the platform itself offers it, so the
    target app gets the real thing whichever representation it asks for:

    * text: ``UTF8_STRING`` / ``text/plain`` (+ ``text/html`` for rich text)
    * files/folders: ``x-special/gnome-copied-files`` + ``x-gnome-copied-files``
      + ``text/uri-list``, with the paths as text for text-only apps
    * images: ``image/png``

    Mutter mirrors the X11 CLIPBOARD into the Wayland clipboard, so
    Wayland-native apps paste from the very same ownership — no second
    writer is needed (or possible: see ``x11clip``).

    Publishing never injects keys. *When* to press Ctrl+V is the
    caller's decision, because it must follow the focus hand-off.
    """

    def __init__(self) -> None:
        self._owner = X11ClipboardOwner()

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> bool:
        """Arm the X11 selection owner (GTK main thread). Idempotent."""
        return self._owner.start()

    def stop(self) -> None:
        self._owner.stop()

    @property
    def available(self) -> bool:
        return self._owner.available

    def owns(self) -> bool:
        """Do we currently own the CLIPBOARD? The capture poller uses this
        so the app never re-captures its own publish as a "new" copy."""
        return self._owner.owns()

    def announced(self) -> bool:
        """Has the X server told the compositor about our latest publish?

        Mutter mirrors the X11 clipboard into Wayland only after that, so
        a Wayland-native app cannot see the clip until it happens.
        """
        return self._owner.announced()

    @property
    def requests_served(self) -> int:
        """Data transfers answered since start-up — lets the caller verify
        that an injected paste actually reached the clipboard."""
        return self._owner.requests_served

    def target_names(self) -> list[str]:
        return self._owner.target_names()

    # -- public API -------------------------------------------------------

    def publish(self, item) -> bool:
        """Publish a history item according to its kind."""
        kind = getattr(item.kind, "value", item.kind)
        if kind == "image":
            return self.publish_image(item.image_png or b"")
        if kind == "uri":
            return self.publish_uris(item.uris)
        return self.publish_text(item.text or "", getattr(item, "html", None))

    def publish_text(self, text: str, html: str | None = None) -> bool:
        """Own the clipboard with text, optionally with its rich-text
        flavour (``text/html``) alongside the plain text."""
        if not text and not html:
            return False
        text = text or ""
        utf8 = text.encode("utf-8")
        targets = [
            ("UTF8_STRING", utf8),
            ("text/plain;charset=utf-8", utf8),
            ("text/plain", utf8),
            ("STRING", text.encode("latin-1", "replace")),  # XA_STRING is Latin-1
        ]
        if html and html.strip():
            targets.append(("text/html", html.encode("utf-8")))
            targets.append(("text/html;charset=utf-8", html.encode("utf-8")))
        return self._owner.publish(targets)

    def publish_uris(self, uris) -> bool:
        """Own the clipboard with a file/folder list, the way a file
        manager does.

        The copied-files targets mark the operation as a *copy* — never
        a cut: pasting from history must not move the user's files.
        Nautilus takes the operation *and* the file list from that one
        target, in its own grammar: ``copy`` then one URI per line, and
        no trailing newline — an empty line makes it refuse the whole
        clipboard. ``text/uri-list`` is the portable form every toolkit
        understands and the text targets carry the paths for apps that
        can only accept text. The URIs themselves are passed through
        untouched.
        """
        uris = [str(u) for u in uris if u]
        if not uris:
            return False
        copied = "\n".join(["copy", *uris]).encode("utf-8")
        uri_list = ("\r\n".join(uris) + "\r\n").encode("utf-8")  # RFC 2483
        paths = "\n".join(_as_path(u) for u in uris)
        targets = [
            ("x-special/gnome-copied-files", copied),  # GTK 3 / most file managers
            ("x-gnome-copied-files", copied),          # GTK 4
            ("text/uri-list", uri_list),
            ("UTF8_STRING", paths.encode("utf-8")),
            ("text/plain;charset=utf-8", paths.encode("utf-8")),
            ("text/plain", paths.encode("utf-8")),
            ("STRING", paths.encode("latin-1", "replace")),
        ]
        return self._owner.publish(targets)

    def publish_image(self, png: bytes) -> bool:
        """Own the clipboard with a PNG image."""
        if not png or not png.startswith(b"\x89PNG\r\n\x1a\n"):
            log.warning("not a png blob, image publish skipped")
            return False
        return self._owner.publish([("image/png", png)])


def _as_path(uri: str) -> str:
    """file:///a/b%20c -> /a/b c; any other URI is shown as written."""
    try:
        parsed = urlparse(uri)
    except ValueError:
        return uri
    if parsed.scheme == "file":
        return unquote(parsed.path)
    return uri


class PasteController:
    """Publishes a clip, then presses Ctrl+V only when it is provably safe.

    The sequence, spread over the main loop:

        publish  →  wait for keyboard focus to leave our windows
                 →  Ctrl+V  →  confirm an app actually read the clipboard

    Nothing is ever typed into the panel or into a window the user is not
    in. If any step cannot be confirmed the paste is *skipped* and the
    clip simply stays on the clipboard — never sent somewhere unexpected.

    Focus states (``focus.WindowFocus.classify``):

    * ``OURS``   — the panel still has focus: keep waiting, never inject.
    * ``CLIENT`` — an X11 app window has focus: that is the target.
    * ``OTHER``  — no X11 app has focus: a Wayland-native app (invisible
      to X) or nothing. Normal when the user came from such an app.

    If the user came from an X11 window that does not get focus back
    (closed, obscured, minimised), the WM is asked to re-activate it once;
    if that fails too, the paste is skipped rather than guessed.
    """

    SETTLE_POLL_MS = 25     # how often focus is re-read while settling
    STABLE_READS = 3        # consecutive clean reads before we press anything
    SETTLE_MAX_MS = 400     # how long to wait for focus to leave us
    RECOVER_MAX_MS = 400    # extra time after asking the WM for the target
    VERIFY_MS = 400         # how long an app gets to read the clipboard
    # A Wayland-native app can only see the clip once the compositor has
    # mirrored our X11 ownership (X11ClipboardOwner.announced). Normally
    # that takes ~1 ms; this is the safety limit.
    ANNOUNCE_MAX_MS = 1500

    PASTED = "pasted"
    UNVERIFIED = "unverified"
    COPY_ONLY = "copy-only"
    ABORTED_FOCUS = "aborted-focus"
    ABORTED_TARGET = "aborted-target"
    ABORTED_ANNOUNCE = "aborted-announce"
    LOST_OWNERSHIP = "lost-ownership"
    PUBLISH_FAILED = "publish-failed"

    _OUTCOME_LOG = {
        PASTED: (logging.DEBUG, "pasted"),
        UNVERIFIED: (logging.WARNING, "Ctrl+V was sent but no app read the "
                     "clipboard — the focused app may paste with a different "
                     "shortcut; the clip is on the clipboard"),
        COPY_ONLY: (logging.INFO, "copied to the clipboard (auto-paste is off "
                    "or key injection is unavailable)"),
        ABORTED_FOCUS: (logging.WARNING, "keyboard focus stayed on the panel — "
                         "paste skipped; the clip is on the clipboard"),
        ABORTED_TARGET: (logging.WARNING, "focus did not return to the window "
                          "it came from — paste skipped; the clip is on the clipboard"),
        LOST_OWNERSHIP: (logging.WARNING, "another app took the clipboard before "
                          "the paste — nothing was injected"),
        ABORTED_ANNOUNCE: (logging.WARNING, "the compositor did not pick up the "
                            "clipboard in time — paste skipped; the clip is on the "
                            "clipboard"),
        PUBLISH_FAILED: (logging.WARNING, "could not put the clip on the clipboard"),
    }

    def __init__(self, writer, injector, focus, on_finish=None,
                 schedule=None, cancel=None, now=None) -> None:
        self._writer = writer
        self._injector = injector
        self._focus = focus
        self._on_finish = on_finish
        self._schedule = schedule or GLib.timeout_add
        self._cancel_source = cancel or GLib.source_remove
        self._now = now or (lambda: GLib.get_monotonic_time() // 1000)
        self._pending = None
        self._target = 0
        self._label = ""
        self._start = 0
        self._stable = 0
        self._recovering = False
        self._served_before = 0
        self.last_outcome: str | None = None

    # -- scheduling --------------------------------------------------------

    def _later(self, ms: int, step) -> None:
        self._pending = self._schedule(ms, step)

    def cancel(self) -> None:
        """Drop a paste that is still waiting (a newer one supersedes it)."""
        if self._pending is not None:
            try:
                self._cancel_source(self._pending)
            except Exception:  # noqa: BLE001 — the source may already be gone
                pass
            self._pending = None

    def _finish(self, outcome: str) -> None:
        self._pending = None
        self.last_outcome = outcome
        level, message = self._OUTCOME_LOG[outcome]
        log.log(level, "%s: %s", self._label or "paste", message)
        if self._on_finish is not None:
            try:
                self._on_finish(outcome)
            except Exception:  # noqa: BLE001
                log.exception("paste finish callback failed")

    # -- the pipeline ------------------------------------------------------

    def paste(self, publish, target: int = 0, label: str = "clip") -> bool:
        """Put ``publish()``'s clip on the clipboard and paste it into the
        app the user came from (``target``: its X11 window, 0 if unknown).

        Returns True once the clip is on the clipboard; the paste itself
        completes asynchronously and ends in ``last_outcome``.
        """
        self.cancel()
        self._label = label
        try:
            ok = bool(publish())
        except Exception:  # noqa: BLE001
            log.exception("publishing %s failed", label)
            ok = False
        if not ok:
            self._finish(self.PUBLISH_FAILED)
            return False
        self._target = target
        self._start = self._now()
        self._stable = 0
        self._recovering = False
        self._later(self.SETTLE_POLL_MS, self._step)
        return True

    def _step(self) -> bool:
        """One focus poll. One-shot: while polling continues the next step
        is scheduled afresh by ``_poll_focus``.

        Always returns False. Returning True would make GLib re-arm this
        same source *as well*, and every poll would double the chain —
        each chain then pressing Ctrl+V on its own (one click, many
        pastes). Exactly one pending step at a time, or none.
        """
        if not self._poll_focus():
            self._pending = None
        return False

    def _poll_focus(self) -> bool:
        state = self._focus.classify()
        if state == WindowFocus.OURS:
            self._stable = 0
        elif state == WindowFocus.CLIENT or (state == WindowFocus.OTHER and not self._target):
            self._stable += 1
        else:
            # OTHER although the user came from an X11 window: focus has
            # not reached that window yet.
            self._stable = 0

        if self._stable >= self.STABLE_READS:
            # No X11 app has focus, so the target is Wayland-native: it
            # reads the *compositor's* copy of the clipboard, which only
            # exists once our ownership has been announced. Pasting before
            # that would paste whatever was there before.
            if state == WindowFocus.OTHER and not self._announced():
                if self._now() - self._start < self.ANNOUNCE_MAX_MS:
                    self._later(self.SETTLE_POLL_MS, self._step)
                    return True
                self._finish(self.ABORTED_ANNOUNCE)
                return False
            self._press()
            return False

        waited = self._now() - self._start
        limit = self.SETTLE_MAX_MS + (self.RECOVER_MAX_MS if self._recovering else 0)
        if waited < limit:
            self._later(self.SETTLE_POLL_MS, self._step)
            return True
        if self._target and not self._recovering:
            self._recovering = True
            self._start = self._now()
            log.info("%s: focus was not handed back to the target window; "
                     "asking the window manager", self._label)
            self._focus.activate(self._target)
            self._later(self.SETTLE_POLL_MS, self._step)
            return True
        if state == WindowFocus.OURS:
            self._finish(self.ABORTED_FOCUS)
        else:
            self._finish(self.ABORTED_TARGET)
        return False

    def _announced(self) -> bool:
        tell = getattr(self._writer, "announced", None)
        return True if tell is None else bool(tell())

    def _press(self) -> None:
        """Focus is off our UI: press Ctrl+V against our own clipboard."""
        if not self._writer.owns():
            # Pasting now would paste whatever else took the clipboard.
            self._finish(self.LOST_OWNERSHIP)
            return
        # Baseline BEFORE the keystroke: a fast app may read the
        # clipboard while the injection call is still returning.
        self._served_before = self._writer.requests_served
        if not self._injector.inject_ctrl_v():
            self._finish(self.COPY_ONLY)
            return
        self._later(self.VERIFY_MS, self._verify)

    def _verify(self) -> bool:
        self._pending = None
        if self._writer.requests_served > self._served_before or not self._writer.owns():
            self._finish(self.PASTED)
        else:
            self._finish(self.UNVERIFIED)
        return False
