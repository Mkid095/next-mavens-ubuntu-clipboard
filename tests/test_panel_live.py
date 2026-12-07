"""The panel's own half of the paste contract (needs a display; skips otherwise).

A clip or a snippet picked in the panel must never be pasted into the
panel itself: the window hides first and only then is the clip activated.
"""

import os
from datetime import datetime, timezone

os.environ.setdefault("GDK_BACKEND", "x11")

import pytest  # noqa: E402

pytest.importorskip("gi")
import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

if Gdk.Display.get_default() is None:
    pytest.skip("GTK cannot open the X display", allow_module_level=True)

from mavens_clipboard.history import ClipItem, ContentKind  # noqa: E402
from mavens_clipboard.panel import ClipRow, PanelWindow  # noqa: E402
from mavens_clipboard.settings import Settings  # noqa: E402

NOW = datetime.now(timezone.utc)


def clip(kind, **fields):
    base = dict(id="abc123def456", kind=kind, text=None, image_png=None,
                content_hash="h", pinned=False, created_at=NOW, last_used_at=NOW)
    base.update(fields)
    return ClipItem(**base)


class FocusSpy:
    """Stands in for focus.WindowFocus and records what the panel asks of it."""

    def __init__(self):
        self.registered = []
        self.remembered = 0

    def add_panel_window(self, native_id):
        self.registered.append(native_id)

    def remember_target(self):
        self.remembered += 1
        return 0


def spying_on_hide(window, calls):
    """Record every hide() in ``calls`` so a test can prove the window is
    hidden *before* a clip is activated (the window is never mapped in
    these tests, so visibility itself would prove nothing)."""
    real_hide = window.hide
    window.hide = lambda: (calls.append("hide"), real_hide())[1]
    return calls


@pytest.fixture
def panel():
    calls = []
    focus = FocusSpy()
    window = PanelWindow(
        application=None,
        items=[clip(ContentKind.TEXT, text="first clip"),
               clip(ContentKind.URI, text="file:///tmp/a%20b.txt\nfile:///tmp/b.txt")],
        images={},
        on_capture_now=lambda: None,
        on_pin=lambda _cid: None,
        on_delete=lambda _cid: None,
        on_clear=lambda: calls.append("clear"),
        on_activate_item=lambda cid: calls.append(("item", cid)),
        on_activate_snippet=lambda text: calls.append(("snippet", text)),
        get_settings=Settings,
        update_settings=lambda _s: None,
        get_items=lambda: [],
        get_pin_state=lambda _cid: False,
        focus=focus,
    )
    spying_on_hide(window, calls)
    yield window, calls, focus
    window.destroy()


def pump(seconds):
    deadline = GLib.get_monotonic_time() + seconds * 1_000_000
    while GLib.get_monotonic_time() < deadline:
        if not GLib.MainContext.default().iteration(False):
            GLib.usleep(2000)


def test_picking_a_clip_hides_the_panel_before_activating_it(panel):
    window, calls, _focus = panel
    row = next(r for r in window._list.get_children() if r.item.kind is ContentKind.TEXT)
    window._on_row_activated(window._list, row)
    assert calls == ["hide"]                 # hidden first, not activated yet
    pump(0.3)
    assert calls == ["hide", ("item", row.item.id)]


def test_a_snippet_is_pasted_not_typed_into_the_panel(panel):
    """Snippet buttons used to fire their paste while the panel was still
    open — straight into its own search entry."""
    window, calls, _focus = panel
    assert window._emoji_page.activate_first_visible() is True
    assert calls == ["hide"]                 # the panel gets out of the way first
    pump(0.3)
    assert len(calls) == 2 and calls[1][0] == "snippet"


def test_the_clear_button_actually_clears(panel):
    """Regression. "clicked" hands the button to the handler, so a zero-arg
    _clear_clicked raised TypeError and the button did nothing at all."""
    window, calls, _focus = panel
    window._clear_btn.clicked()
    assert calls == ["clear"]


def test_the_clear_button_is_small_and_crisp(panel):
    """The user asked for a smaller button without the pill radius."""
    window, _calls, _focus = panel
    sc = window._clear_btn.get_style_context()
    natural, _minimum = window._clear_btn.get_preferred_size()
    assert natural.height <= 24, natural.height
    assert sc.get_property("border-radius", 0) == 6


def test_return_key_on_a_selected_clip_takes_the_same_path(panel):
    window, calls, _focus = panel
    row = window._list.get_children()[0]
    window._list.select_row(row)
    window._on_key_press(window, fake_key(Gdk.KEY_Return))
    assert calls == ["hide"]
    pump(0.3)
    assert calls == ["hide", ("item", row.item.id)]


def fake_key(keyval):
    event = Gdk.Event.new(Gdk.EventType.KEY_PRESS)
    event.key.keyval = keyval
    return event


def test_panel_reads_where_the_user_came_from_before_taking_focus(panel):
    """Once the panel is shown it *is* the focused window — too late to
    ask "where was the user?"."""
    window, _calls, focus = panel
    seen = {}
    window.present = lambda: seen.__setitem__("remembered_by_present", focus.remembered)
    window.present_panel()
    assert seen == {"remembered_by_present": 1}


def test_panel_registers_its_own_x11_window_with_the_tracker(panel):
    window, _calls, focus = panel
    window.realize()                         # creates the X window, shows nothing
    assert len(focus.registered) == 1
    assert focus.registered[0] > 0           # a real X11 window id


# -- cards --------------------------------------------------------------


def test_copied_files_render_as_a_file_card():
    row = ClipRow(clip(ContentKind.URI, text="file:///tmp/a%20b.txt\nfile:///tmp/b.txt"),
                  lambda _cid: None, lambda _cid: None)
    texts = [w.get_text() for w in walk(row) if isinstance(w, Gtk.Label)]
    assert "a b.txt  (+1 more)" in texts       # names, not URI strings
    assert "files" in texts
    assert "/tmp" in texts                     # the folder they live in
    assert not any("file://" in t for t in texts)


def test_rich_text_is_badged():
    row = ClipRow(clip(ContentKind.TEXT, text="words", html="<b>words</b>"),
                  lambda _cid: None, lambda _cid: None)
    texts = [w.get_text() for w in walk(row) if isinstance(w, Gtk.Label)]
    assert "rich" in texts


def test_plain_text_has_no_kind_badge():
    row = ClipRow(clip(ContentKind.TEXT, text="words"),
                  lambda _cid: None, lambda _cid: None)
    texts = [w.get_text() for w in walk(row) if isinstance(w, Gtk.Label)]
    assert "rich" not in texts and "files" not in texts


def walk(widget):
    yield widget
    if isinstance(widget, Gtk.Container):
        for child in widget.get_children():
            yield from walk(child)


# -- preferences dialog ----------------------------------------------------


@pytest.fixture
def prefs():
    """A real PreferencesDialog over a store of settings nothing else touches."""
    from mavens_clipboard.panel import PreferencesDialog

    saved = []
    current = Settings()
    dialog = PreferencesDialog(None, lambda: current, saved.append)
    dialog.realize()
    dialog.show_all()
    yield dialog, saved
    dialog.destroy()


def test_the_theme_choice_previews_immediately(prefs):
    """Picking a theme must show it at once, not only after Save."""
    dialog, _saved = prefs
    assert dialog.get_style_context().has_class("theme-dark") is True
    dialog._theme_light.set_active(True)
    assert dialog.get_style_context().has_class("theme-dark") is False
    dialog._theme_dark.set_active(True)
    assert dialog.get_style_context().has_class("theme-dark") is True


def test_cancelling_keeps_the_saved_theme(prefs):
    """The preview is only a preview: nothing is written until Save."""
    dialog, saved = prefs
    dialog._theme_light.set_active(True)
    assert saved == []                       # nothing written until Save
    assert dialog._build_settings().theme == "light"


def test_saving_writes_every_setting(prefs):
    """The panel size and the item cap used to be reachable only from the CLI."""
    dialog, _saved = prefs
    dialog._max_items.set_value(123)
    dialog._item_bytes.set_value(7)
    dialog._capture.set_active(False)
    dialog._paste.set_active(False)
    dialog._panel_w.set_value(820)
    dialog._panel_h.set_value(610)
    dialog._theme_light.set_active(True)
    built = dialog._build_settings()
    assert (built.max_items, built.max_item_bytes) == (123, 7 * (1 << 20))
    assert (built.capture_images, built.auto_paste) == (False, False)
    assert (built.panel_width, built.panel_height) == (820, 610)
    assert built.theme == "light"


def test_reset_restores_the_defaults_in_the_form(prefs):
    dialog, _saved = prefs
    dialog._max_items.set_value(9)
    dialog._theme_light.set_active(True)
    dialog._reset()
    assert dialog._max_items.get_value_as_int() == 50
    assert dialog._item_bytes.get_value_as_int() == 4
    assert dialog._theme_dark.get_active() is True


def test_every_row_has_a_description(prefs):
    """A bare label per setting was the old dialog; each row explains itself."""
    dialog, _saved = prefs
    rows = []

    def walk(widget):
        if isinstance(widget, Gtk.Box) and widget.get_style_context().has_class("mpref-row"):
            rows.append(widget)
        if isinstance(widget, Gtk.Container):
            for child in widget.get_children():
                walk(child)

    walk(dialog)
    assert len(rows) == 6
    for row in rows:
        labels = [c for c in row.get_children()[0].get_children() if isinstance(c, Gtk.Label)]
        assert len(labels) == 2, "each row needs a title and a description"
        assert labels[1].get_text().strip()
