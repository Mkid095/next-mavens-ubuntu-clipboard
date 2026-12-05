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
- screenshots are grabbed via the xdg-desktop-portal Screenshot portal
  (the compositor does the pixel work; no graphics dependency here).
- write-back publishes to both the X11 CLIPBOARD (in-process) and the
  Wayland clipboard (via the persistent mavens-clipwatch helper), so
  any app on either protocol can paste the item.
"""

from __future__ import annotations

import logging
import os
import sys

log = logging.getLogger(__name__)

APP_ID = "dev.mavens.Clipboard"


def _run_daemon(verbose: bool = False, show_panel: bool = False) -> int:
    # Force the X11/XWayland backend BEFORE any GTK import so the
    # background poller and the in-process write-back both work on this
    # Wayland session. The session still composites us through mutter.
    os.environ["GDK_BACKEND"] = "x11"

    import gi

    gi.require_version("Gtk", "3.0")
    from gi.repository import Gio, GLib, Gtk

    from .capture import ClipPoller
    from .clipwatch import ClipWatch
    from .history import HistoryStore
    from .panel import PanelWindow
    from .paste import ClipboardWriter, PasteInjector
    from .screenshot import Screenshot
    from .settings import SettingsStore

    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    settings_store = SettingsStore()
    history = HistoryStore(os.path.expanduser("~/.local/share/mavens-clipboard/history.db"))

    injector = PasteInjector(settings_store.load().auto_paste)
    writer = ClipboardWriter(injector)

    # Persistent Wayland helper — used only for Wayland-clipboard
    # write-back; capture never depends on it.
    cw = ClipWatch(_find_helper())
    cw.start()

    shot = Screenshot(APP_ID)

    def _grant_screenshot_perm():
        shot.grant_permission()
        return False  # one-shot idle source

    GLib.idle_add(_grant_screenshot_perm)

    app = Gtk.Application(application_id=APP_ID,
                         flags=Gio.ApplicationFlags.FLAGS_NONE)
    window = None

    # -- capture callbacks (main thread) --------------------------------

    def on_clip_change(text, image_png) -> None:
        s = settings_store.load()
        if image_png and s.capture_images:
            if history.add_image(image_png, s.max_items, s.max_item_bytes):
                log.debug("captured image (%d bytes)", len(image_png))
        elif text:
            if history.add_text(text, s.max_items, s.max_item_bytes):
                log.debug("captured text (%d chars)", len(text))

    poller = ClipPoller(on_clip_change)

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

    def on_activate_item(clip_id: str) -> None:
        item = history.get(clip_id)
        if item is None:
            return
        if item.kind.value == "text":
            ok = writer.write_text(item.text or "")
            # also publish to the Wayland clipboard for wl-native apps
            try:
                cw.write_text(item.text or "")
            except Exception:  # noqa: BLE001
                pass
        else:
            # Image paste in two stages: publish the PNG on the X11
            # CLIPBOARD (in-process, persistent owner) AND on the Wayland
            # clipboard, then inject Ctrl+V a few ms later so the target
            # app's fetch lands on our freshly owned selection instead of
            # the previous owner.
            ok = writer.publish_image(item.image_png or b"")
            try:
                cw.write_image(item.image_png or b"")
            except Exception:  # noqa: BLE001
                pass
            GLib.timeout_add(150, lambda: writer.paste_now() or False)
        history.touch(clip_id)
        if not ok:
            log.warning("write-back failed for %s", clip_id[:8])

    def on_activate_snippet(text: str) -> None:
        writer.write_text(text)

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
            on_activate_item=on_activate_item,
            on_activate_snippet=on_activate_snippet,
            get_settings=get_settings,
            update_settings=update_settings,
            get_items=history.list,
            get_pin_state=history.get_pin_state,
        )

    def do_startup(_app) -> None:
        app.hold()
        if not poller.start():
            log.warning("background capture disabled (no X11 display)")
        log.info("mavens-clipboard daemon started (%s)", APP_ID)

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
        poller.stop()
        cw.stop()
        app.release()
        app.quit()

    app.connect("startup", do_startup)
    app.connect("activate", do_activate)

    for name, fn in (("toggle", do_activate), ("show", do_show),
                     ("screenshot", do_screenshot), ("quit", do_quit)):
        action = Gio.SimpleAction.new(name, None)
        action.connect("activate", lambda _a, _p, f=fn: f())
        app.add_action(action)

    app.register(None)
    if show_panel:
        ensure_window().present_panel()
    # keep the loop alive; the daemon is headless
    GLib.MainLoop().run()
    cw.stop()
    return 0


def _find_helper() -> str:
    """Locate the clipwatch helper binary (Wayland write-back only)."""
    import shutil

    local = os.path.expanduser("~/.local/share/mavens-clipboard/clipwatch")
    if os.path.exists(local):
        return local
    found = shutil.which("mavens-clipwatch")
    if found:
        return found
    return "mavens-clipwatch"


def _send_action(action: str) -> bool:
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
    probe.activate_action(action, None)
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
        kind = "img" if item.kind.value == "image" else "txt"
        preview = (item.text or "").splitlines()[0][:50] if item.kind.value == "text" else "[image]"
        print(f"{item.id[:8]} {kind:>3}  {preview}")
    return 0


def _cmd_clear() -> int:
    from .history import HistoryStore

    history = HistoryStore(os.path.expanduser("~/.local/share/mavens-clipboard/history.db"))
    removed = history.clear_unpinned()
    print(f"cleared {removed} items (pinned kept)")
    return 0


def _cmd_paste(prefix: str) -> int:
    import os

    from .history import HistoryStore
    from .paste import ClipboardWriter, PasteInjector
    from .settings import SettingsStore

    os.environ["GDK_BACKEND"] = "x11"  # X11/XWayland selection, like the daemon
    history = HistoryStore(os.path.expanduser("~/.local/share/mavens-clipboard/history.db"))
    for item in history.list():
        if item.id.startswith(prefix):
            s = SettingsStore().load()
            injector = PasteInjector(s.auto_paste)
            writer = ClipboardWriter(injector)
            if item.kind.value == "text":
                ok = writer.write_text(item.text or "")
            else:
                ok = writer.publish_image(item.image_png or b"")
                injector.inject_ctrl_v()
            print(f"activated {item.id[:8]} pasted={ok}")
            return 0
    print(f"no item matching {prefix!r}", file=sys.stderr)
    return 1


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
