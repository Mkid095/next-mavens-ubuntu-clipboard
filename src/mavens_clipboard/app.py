"""Mavens Clipboard daemon + CLI.

    mavens-clipboard              # run the daemon in the foreground
    mavens-clipboard toggle       # show/hide the panel (Super+V invokes this)
    mavens-clipboard list         # print history to stdout
    mavens-clipboard clear        # clear unpinned history
    mavens-clipboard paste <id>   # copy+paste an item by id prefix
    mavens-clipboard config [k v] # show or change a setting
    mavens-clipboard quit         # stop the daemon
    mavens-clipboard import <winclip.db>   # import a WinClip history file

The daemon is single-instance over D-Bus (Gtk.Application); later CLI
invocations just poke the running instance.

Capture model on this GNOME Wayland desktop (verified empirically):
- the X11/XWayland selection is the only clipboard a *background* client
  can read; the daemon therefore runs its GTK stack on the x11 backend
  and polls the CLIPBOARD in-process every ~1.5 s (no focus, no spawns).
  Mutter mirrors Wayland-native copies into it, so those are captured
  too — as text, rich text, images or file lists, whichever they are.
- screenshots are grabbed via the xdg-desktop-portal Screenshot portal
  (the compositor does the pixel work; no graphics dependency here).

Paste model (verified the same way — see ``x11clip.py`` and ``paste.py``):
- Mutter only lets the *keyboard-focused* Wayland client set the
  clipboard, so no background helper can write the Wayland clipboard.
  The daemon instead owns the X11 CLIPBOARD natively with every target
  of the clip, and Mutter mirrors that ownership into the Wayland
  clipboard: one owner serves Wayland-native apps and X11 apps alike.
- Ctrl+V is injected only after the panel is hidden and keyboard focus
  has demonstrably moved off our own windows, and the paste is confirmed
  afterwards (``paste.PasteController``).
"""

from __future__ import annotations

import logging
import os
import sys

log = logging.getLogger(__name__)

APP_ID = "dev.mavens.Clipboard"


def _run_daemon(verbose: bool = False, show_panel: bool = False) -> int:
    # Force the X11/XWayland backend BEFORE any GTK import so the
    # background poller works on this Wayland session. The session still
    # composites us through mutter.
    os.environ["GDK_BACKEND"] = "x11"

    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gio, GLib, Gtk

    from .capture import ClipPoller
    from .focus import WindowFocus
    from .history import HistoryStore
    from .panel import PanelWindow
    from .paste import ClipboardWriter, PasteController, PasteInjector
    from .screenshot import Screenshot
    from .settings import SettingsStore

    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    settings_store = SettingsStore()
    history = HistoryStore(os.path.expanduser("~/.local/share/mavens-clipboard/history.db"))

    injector = PasteInjector(settings_store.load().auto_paste)
    writer = ClipboardWriter()          # native X11 CLIPBOARD owner
    focus = WindowFocus()               # "where is the user coming from?"
    paster = PasteController(writer, injector, focus)

    shot = Screenshot(APP_ID)

    def _grant_screenshot_perm():
        shot.grant_permission()
        return False  # one-shot idle source

    GLib.idle_add(_grant_screenshot_perm)

    app = Gtk.Application(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.FLAGS_NONE)
    window = None

    # -- capture callbacks (main thread) --------------------------------

    def on_clip_change(text, image_png, uris, html) -> None:
        """A new value on the clipboard (background capture)."""
        s = settings_store.load()
        if uris:
            # copied files/folders stay what they are — never path text
            if history.add_uris(uris, s.max_items, s.max_item_bytes):
                log.debug("captured %d file(s)", len(uris))
        elif image_png and s.capture_images:
            if history.add_image(image_png, s.max_items, s.max_item_bytes):
                log.debug("captured image (%d bytes)", len(image_png))
        elif text:
            if history.add_text(text, s.max_items, s.max_item_bytes, html):
                log.debug("captured text (%d chars%s)", len(text),
                          ", rich" if html else "")

    # Our own publish must never come back as a "new" copy.
    poller = ClipPoller(on_clip_change, is_self_owned=writer.owns)

    def capture_now() -> None:
        """Panel just opened: grab whatever is currently on the clipboard."""
        poller.poll_once()

    def capture_screenshot() -> None:
        """Grab the whole screen into the history (super-hotkey driven)."""
        png = shot.capture()
        if not png:
            log.info("screenshot unavailable (portal)")
            return
        s = settings_store.load()
        if s.capture_images and history.add_image(png, s.max_items, s.max_item_bytes):
            log.info("captured screenshot (%d bytes)", len(png))

    # -- activation (the paste pipeline) --------------------------------

    def activate(clip_id: str) -> None:
        """Publish a history item and paste it where the user came from.

        ``clip_id`` may be an id prefix (the CLI and the D-Bus action
        accept one). The panel has already hidden itself.
        """
        item = history.get(clip_id)
        if item is None:
            item = next((i for i in history.list() if i.id.startswith(clip_id)), None)
        if item is None:
            log.warning("no clip matches %r", clip_id[:12])
            return
        if paster.paste(lambda: writer.publish(item), target=focus.target(),
                        label=f"clip {item.id[:8]}"):
            history.touch(item.id)

    def activate_text(text: str) -> None:
        """Paste a snippet (emoji, kaomoji, symbol) like any other clip."""
        paster.paste(lambda: writer.publish_text(text), target=focus.target(),
                     label="snippet")

    def on_pin(clip_id: str) -> None:
        history.toggle_pin(clip_id)

    def on_delete(clip_id: str) -> None:
        history.delete(clip_id)

    def on_clear() -> None:
        log.info("cleared %d items", history.clear_unpinned())

    def get_settings():
        return settings_store.load()

    def update_settings(new) -> None:
        settings_store.save(new)
        injector.auto_paste = new.auto_paste

    def build_window() -> PanelWindow:
        return PanelWindow(
            application=app,
            items=history.list(),
            images={},
            on_capture_now=capture_now,
            on_screenshot=capture_screenshot,
            on_pin=on_pin,
            on_delete=on_delete,
            on_clear=on_clear,
            on_activate_item=activate,
            on_activate_snippet=activate_text,
            get_settings=get_settings,
            update_settings=update_settings,
            get_items=history.list,
            get_pin_state=history.get_pin_state,
            focus=focus,
        )

    def do_startup(_app) -> None:
        app.hold()
        log.info("mavens-clipboard daemon started (%s)", APP_ID)
        _try_background()

    def _try_background() -> None:
        """Arm capture / publish / focus, retrying until the X11 side is up.

        The user service starts from ``graphical-session.target``, which can
        reach it *before* mutter has brought XWayland up. The first boot is
        the window where the display is still missing; without a retry the
        daemon would stay half-disabled for the whole session — no capture,
        no native paste. Everything the user copied is already on disk
        (history.db); this just re-arms the live side. Each start() is
        idempotent, so every 5 s we start only what hasn't come up yet.
        """
        starters = (
            ("background capture", poller.start),
            ("clipboard publish", writer.start),
            ("focus checks", focus.start),
        )
        missing = [name for name, start in starters if not start()]
        for name in missing:
            log.warning("%s unavailable at boot (no X display yet) — "
                        "will retry every 5 s", name)
        if not missing:
            return

        def retry() -> bool:
            missing = [name for name, start in starters if not start()]
            if not missing:
                log.info("X display is up: %s now armed",
                         ", ".join(n for n, _ in starters))
                return False  # all up: stop the timer
            log.info("waiting for the X display to come up (still missing: %s)",
                     ", ".join(missing))
            return True

        GLib.timeout_add(5000, retry)

    def ensure_window() -> PanelWindow:
        nonlocal window
        if window is None:
            window = build_window()
        return window

    def do_activate() -> None:
        ensure_window().toggle()

    def do_show() -> None:
        ensure_window().present_panel()

    def do_screenshot() -> None:
        capture_screenshot()

    def do_quit() -> None:
        paster.cancel()
        poller.stop()
        focus.stop()
        writer.stop()
        app.release()
        app.quit()

    app.connect("startup", do_startup)
    app.connect("activate", do_activate)

    for name, fn in (("toggle", do_activate), ("show", do_show),
                     ("screenshot", do_screenshot), ("quit", do_quit)):
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", lambda _a, _p, f=fn: f())
        app.add_action(action)

    # `mavens-clipboard paste <id>`: the daemon owns the clipboard for the
    # rest of the session and runs the same focus-checked paste as the panel.
    paste_action = Gio.SimpleAction.new("paste", GLib.VariantType("s"))
    paste_action.connect("activate", lambda _a, param: activate(param.unpack())
                         if param is not None else None)
    app.add_action(paste_action)

    app.register(None)
    if show_panel:
        ensure_window().present_panel()
    # keep the loop alive; the daemon is headless
    GLib.MainLoop().run()
    paster.cancel()
    focus.stop()
    writer.stop()
    return 0


def _send_action(action: str, parameter=None) -> bool:
    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gio, GLib

    probe = Gio.Application(application_id=APP_ID,
                           flags=Gio.ApplicationFlags.FLAGS_NONE)
    try:
        probe.register(None)
    except GLib.Error as exc:
        log.error("could not reach the session bus: %s", exc.message)
        return False
    if not probe.get_is_remote():
        return False
    probe.activate_action(action, parameter)
    return True


def _cmd_toggle() -> int:
    if _send_action("toggle"):
        return 0
    print("daemon not running; starting it with the panel open", file=sys.stderr)
    return _run_daemon()


def _cmd_list() -> int:
    from .history import HistoryStore

    history = HistoryStore(os.path.expanduser("~/.local/share/mavens-clipboard/history.db"))
    items = history.list()
    if not items:
        print("(history is empty)")
        return 0
    for item in items:
        preview = "[image]" if item.kind.value == "image" else item.preview
        print(f"{item.id[:8]} {item.kind.value:>3}  {preview[:50]}")
    return 0


def _cmd_clear() -> int:
    from .history import HistoryStore

    history = HistoryStore(os.path.expanduser("~/.local/share/mavens-clipboard/history.db"))
    removed = history.clear_unpinned()
    print(f"cleared {removed} items (pinned kept)")
    return 0


def _cmd_paste(prefix: str) -> int:
    from .history import HistoryStore

    history = HistoryStore(os.path.expanduser("~/.local/share/mavens-clipboard/history.db"))
    item = next((i for i in history.list() if i.id.startswith(prefix)), None)
    if item is None:
        print(f"no item matching {prefix!r}", file=sys.stderr)
        return 1

    import gi
    from gi.repository import GLib

    if _send_action("paste", GLib.Variant("s", item.id)):
        print(f"pasting {item.id[:8]} (daemon)")
        return 0
    print("daemon not running; pasting from this process "
          "(clipboard ownership ends with it)", file=sys.stderr)
    return _paste_standalone(item)


def _paste_standalone(item) -> int:
    """Run the paste pipeline here, without the daemon."""
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import GLib

    from .focus import WindowFocus
    from .paste import ClipboardWriter, PasteController, PasteInjector
    from .settings import SettingsStore

    loop = GLib.MainLoop()
    writer = ClipboardWriter()
    focus = WindowFocus()
    paster = PasteController(writer, PasteInjector(SettingsStore().load().auto_paste),
                             focus, on_finish=lambda _outcome: loop.quit())
    if not writer.start():
        print("no X display: cannot put the clip on the clipboard", file=sys.stderr)
        return 1
    focus.start()
    paster.paste(lambda: writer.publish(item), target=0, label=f"clip {item.id[:8]}")
    GLib.timeout_add_seconds(5, lambda: (loop.quit(), False)[1])  # never hang a shell
    loop.run()
    focus.stop()
    writer.stop()
    print(f"activated {item.id[:8]} ({paster.last_outcome})")
    return 0


def _cmd_config(args: list) -> int:
    import dataclasses

    from .settings import SettingsStore

    store = SettingsStore()
    settings = store.load()

    if not args:
        for f in dataclasses.fields(settings):
            print(f"{f.name} = {getattr(settings, f.name)!r}")
        return 0
    name, value = args[0], args[1]
    field = next((f for f in dataclasses.fields(settings) if f.name == name), None)
    if field is None:
        print(f"unknown setting {name!r}", file=sys.stderr)
        return 1
    current = getattr(settings, name)
    new_value = type(current)(value)
    try:
        updated = dataclasses.replace(settings, **{name: new_value})
        store.save(updated)
        print(f"{name} = {new_value!r}")
    except (TypeError, ValueError) as exc:
        print(f"invalid value: {exc}", file=sys.stderr)
        return 1
    return 0


def _cmd_quit() -> int:
    if _send_action("quit"):
        print("daemon stopped")
        return 0
    print("daemon is not running", file=sys.stderr)
    return 1


def _cmd_import(db_path: str) -> int:
    """Import a WinClip history.db into our store (one-time migration)."""
    import sqlite3

    from .history import HistoryStore

    src = os.path.expanduser(db_path)
    if not os.path.exists(src):
        print(f"no such file: {src}", file=sys.stderr)
        return 1
    our = HistoryStore(os.path.expanduser("~/.local/share/mavens-clipboard/history.db"))
    winclip_db = sqlite3.connect(src)
    rows = winclip_db.execute(
        "SELECT id, kind, text_content, image_content, content_hash,"
        " pinned, created_at, last_used_at FROM clips"
    ).fetchall()
    n = 0
    for r in rows:
        our.import_row(r[0], r[1], r[2], r[3], r[4], bool(r[5]), r[6], r[7])
        n += 1
    print(f"imported {n} items from WinClip")
    return 0


def main(argv: list | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return _run_daemon()
    cmd, rest = args[0], args[1:]
    if cmd == "daemon":
        return _run_daemon()
    if cmd == "toggle":
        return _cmd_toggle()
    if cmd == "list":
        return _cmd_list()
    if cmd == "clear":
        return _cmd_clear()
    if cmd == "paste":
        if not rest:
            print("usage: mavens-clipboard paste <id-prefix>", file=sys.stderr)
            return 1
        return _cmd_paste(rest[0])
    if cmd == "config":
        if len(rest) == 1:
            print("usage: mavens-clipboard config <key> <value>", file=sys.stderr)
            return 1
        return _cmd_config(rest)
    if cmd == "quit":
        return _cmd_quit()
    if cmd == "import":
        if not rest:
            print("usage: mavens-clipboard import <winclip-history.db>",
                  file=sys.stderr)
            return 1
        return _cmd_import(rest[0])
    if cmd in ("help", "--help", "-h"):
        print(__doc__)
        return 0
    print(f"unknown command: {cmd}\n", file=sys.stderr)
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
