"""ClipboardWriter + the capture poller against the real X server.

Publishes each kind of clip through the writer and reads it back with a
real GTK clipboard client — the same code the daemon uses to *capture* —
so "what we publish is what an app gets", and our own publish is never
mistaken for a new copy. Needs a graphical session (skips otherwise).
"""

import os
import time
from datetime import datetime, timezone

os.environ.setdefault("GDK_BACKEND", "x11")

import pytest  # noqa: E402

pytest.importorskip("gi")
import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk  # noqa: E402

if Gdk.Display.get_default() is None:
    pytest.skip("GTK cannot open the X display", allow_module_level=True)

from mavens_clipboard.capture import ClipPoller  # noqa: E402
from mavens_clipboard.history import ClipItem, ContentKind  # noqa: E402
from mavens_clipboard.paste import ClipboardWriter  # noqa: E402

URIS = ["file:///tmp/a%20b.txt", "file:///home/me/Documents"]
PATHS = "/tmp/a b.txt\n/home/me/Documents"


@pytest.fixture(scope="module")
def writer():
    writer = ClipboardWriter()
    if not writer.start():
        pytest.skip("no X display (run inside the graphical session)")
    yield writer
    writer.stop()


def pump_until(done, timeout=3.0):
    ctx = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while not done() and time.monotonic() < deadline:
        if not ctx.iteration(False):
            time.sleep(0.002)
    assert done(), "the GTK clipboard client never got its answer"


def gtk_read():
    """What an X11 GTK app sees on the clipboard right now."""
    out = {"n": 0}
    clip = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
    def on_text(_c, text, _u):
        out["text"] = text
        out["n"] += 1
    def on_uris(_c, uris, _u):
        out["uris"] = list(uris) if uris else None
        out["n"] += 1
    def on_html(_c, sel, _u):
        # GTK only decodes the text targets it knows; read text/html raw
        out["html"] = (bytes(sel.get_data()).decode("utf-8")
                       if sel.get_length() > 0 else None)
        out["n"] += 1
    def on_image(_c, pb, _u):
        out["image"] = pb
        out["n"] += 1
    clip.request_text(on_text, None)
    clip.request_uris(on_uris, None)
    clip.request_contents(Gdk.Atom.intern("text/html", False), on_html, None)
    clip.request_image(on_image, None)
    pump_until(lambda: out["n"] >= 4)
    return out


def png_bytes(w=16, h=16):
    pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, w, h)
    ok, buf = pb.save_to_bufferv("png", None, None)
    assert ok
    return bytes(buf)


@pytest.mark.parametrize("publish, expected", [
    (lambda w: w.publish_text("hello ✓"), {"text": "hello ✓", "uris": None, "html": None}),
    (lambda w: w.publish_text("Bold words", "<b>Bold</b> words"),
     {"text": "Bold words", "html": "<b>Bold</b> words", "uris": None}),
    (lambda w: w.publish_uris(URIS), {"uris": URIS, "text": PATHS, "html": None}),
], ids=["plain", "rich", "files"])
def test_what_we_publish_is_what_a_gtk_app_gets(writer, publish, expected):
    assert publish(writer)
    assert writer.owns()
    seen = gtk_read()
    for key, value in expected.items():
        assert seen.get(key) == value, key


def test_copied_files_marker_parses_the_way_nautilus_reads_it(writer):
    """Regression. Nautilus takes the operation *and* the file list from
    ``x-special/gnome-copied-files`` and refuses the whole clipboard if the
    text has an empty line — so a trailing newline (which this used to
    write) made every real paste into a folder vanish silently."""
    assert writer.publish_uris(URIS)
    seen = {"n": 0}

    def on_marker(_c, sel, _u):
        seen["marker"] = bytes(sel.get_data()).decode("utf-8")
        seen["n"] += 1

    Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).request_contents(
        Gdk.Atom.intern("x-special/gnome-copied-files", False), on_marker, None)
    pump_until(lambda: seen["n"] >= 1)

    assert seen["marker"] == "copy\nfile:///tmp/a%20b.txt\nfile:///home/me/Documents"
    lines = seen["marker"].split("\n")             # Nautilus's grammar
    assert lines[0] == "copy"                      # never "cut": history must not move files
    assert all(lines[1:])                          # "must not have empty lines"


def test_image_is_served_as_png(writer):
    png = png_bytes()
    assert writer.publish_image(png)
    seen = gtk_read()
    ok, buf = seen["image"].save_to_bufferv("png", None, None)
    assert ok and bytes(buf) == png
    assert seen["text"] is None and seen["uris"] is None


def test_corrupt_image_is_refused(writer):
    assert writer.publish_image(b"not a png") is False


def test_publish_dispatches_by_kind(writer):
    now = datetime.now(timezone.utc)

    def item(kind, **fields):
        base = dict(id="abc123", kind=kind, text=None, image_png=None,
                    content_hash="h", pinned=False, created_at=now, last_used_at=now)
        base.update(fields)
        return ClipItem(**base)

    assert writer.publish(item(ContentKind.URI, text="\n".join(URIS)))
    assert gtk_read()["uris"] == URIS
    assert writer.publish(item(ContentKind.IMAGE, image_png=png_bytes()))
    assert gtk_read()["image"] is not None
    assert writer.publish(item(ContentKind.TEXT, text="plain words", html="<i>words</i>"))
    seen = gtk_read()
    assert (seen["text"], seen["html"]) == ("plain words", "<i>words</i>")


def test_poller_never_captures_the_apps_own_publish(writer):
    seen = []
    poller = ClipPoller(lambda *values: seen.append(values), is_self_owned=writer.owns)
    poller.start(poll=False)
    poller._last_key = ("stale", None, None, None)
    assert writer.publish_text("our own publish")
    assert poller.poll_once() is False
    assert seen == []
    assert poller._last_key == ()       # the next foreign value counts as new


def test_poller_reads_back_every_flavour(writer):
    """A GTK clipboard client (the daemon's own reader) sees each kind."""
    seen = []
    poller = ClipPoller(lambda *values: seen.append(values))
    poller.start(poll=False)
    poller._last_key = ()
    assert writer.publish_text("Bold words", "<b>Bold</b> words")
    assert poller.poll_once() is True
    assert seen == [("Bold words", None, None, "<b>Bold</b> words")]

    seen.clear()
    poller._last_key = ()
    assert writer.publish_uris(URIS)
    assert poller.poll_once() is True
    text, image, uris, html = seen[0]
    assert uris == URIS and image is None and html is None

    png = png_bytes()
    seen.clear()
    poller._last_key = ()
    assert writer.publish_image(png)
    assert poller.poll_once() is True
    assert seen[0][1] == png
