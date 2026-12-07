"""The Mavens Clipboard panel — a clean light/dark glass flyout in GTK 3.

Tabs: history / emoji / kaomoji / symbols, shown as a pill-shaped segmented
control. The header carries a gradient brand mark, the title with a live
item count, a keyboard-shortcuts hint, and icon actions. Search filters the
active tab. Cards show a text preview or image thumbnail, a kind badge and
a relative timestamp, and pin / delete buttons.

Two fixed palettes (light and dark, set via Settings.theme) are applied
through a CSS provider, so the panel looks the same regardless of the
desktop theme.

Dismiss rules (deliberately no auto-close timers):
- the ✕ button in the header,
- Esc,
- picking an item,
- losing focus *while the pointer is clearly away from the panel*
  (clicking elsewhere). A focus-out with the pointer still on the panel
  is a compositor quirk on GNOME and must not close it.

The window talks to the backend only through injected callables, so it
stays unit-testable and independent of Wayland/SQLite.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional
from urllib.parse import unquote, urlparse

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango  # noqa: E402

from .catalog import EMOJI, KAOMOJI, SYMBOLS  # noqa: E402
from .history import ContentKind  # noqa: E402

log = logging.getLogger(__name__)

_CSS = """
/* ---- window chrome (transparent corners on the RGBA visual) ---- */
window.mavens-panel { background: transparent; }
window.mavens-panel decoration { border-radius: 14px; }
window.mavens-panel headerbar, window.mavens-panel box.titlebar {
    min-height: 0; padding: 0; margin: 0; border: none;
    background: transparent; box-shadow: none;
}

/* ---- panel shell: fixed palettes, light + dark (theme-independent) ---- */
.mpanel {
    background: #f9f9fb;
    border: 1px solid #dcdce2;
    border-radius: 14px;
    color: #111114;
    padding: 12px;
}
.mpanel.theme-dark {
    background: #17181b;
    border-color: #0b0b0d;
    color: #f2f2f4;
}

/* ---- header: gradient brand mark, title + count, ⌘ hint, actions ---- */
.mbrand-sq {
    background: linear-gradient(145deg, #ff8214 0%, #ff6200 100%);
    color: #ffffff;
    font-weight: 700;
    font-size: 1.3em;
    border-radius: 9px;
    min-width: 42px; min-height: 42px;
    padding: 0;
}
.mtitle { font-weight: 700; font-size: 1em; color: #111114; }
.theme-dark .mtitle { color: #f2f2f4; }
.msub { font-size: 0.95em; color: #5f606a; }
.theme-dark .msub { color: #a2a3ab; }
.micon, .maicon {
    background: transparent; border: none; box-shadow: none;
    color: #5f606a;
    padding: 4px; min-width: 34px; min-height: 34px;
    border-radius: 9px;
}
.theme-dark .micon, .theme-dark .maicon { color: #a2a3ab; }
.micon:hover, .maicon:hover {
    background: #eeeef2;
    color: #111114;
}
.theme-dark .micon:hover, .theme-dark .maicon:hover {
    background: #25262a;
    color: #f2f2f4;
}
.maicon.suggested-action {
    color: #ff6a00;
    background: #ffefe2;
}
.theme-dark .maicon.suggested-action {
    color: #ff6a00;
    background: #33210f;
}
.mclear {
    background: transparent;
    border: 1px solid #ff6a00;
    color: #ff6a00;
    border-radius: 6px;
    padding: 0 8px;
    font-size: 0.78em;
    font-weight: 600;
    min-height: 22px;
}
.mclear:hover {
    background: #ffefe2;
    border-color: #ff6a00;
    color: #ff6a00;
}
.theme-dark .mclear:hover { background: #33210f; }
.mcmd {
    background: #eeeef2;
    color: #5f606a;
    border-radius: 999px;
    min-width: 38px; min-height: 38px;
    font-size: 1.15em;
}
.theme-dark .mcmd { background: #25262a; color: #a2a3ab; }

/* ---- tab bar (pill, icon + small grayed label per tab) ---- */
.mtabs {
    background: #eeeef2;
    border: none;
    border-radius: 10px;
    padding: 4px;
    min-height: 0;
}
.theme-dark .mtabs { background: #25262a; }
.mtab {
    background: transparent; border: none; box-shadow: none;
    border-radius: 7px;
    padding: 5px 14px;
    min-width: 62px; min-height: 0;
}
.mtab:hover { background: #ffefe2; }
.theme-dark .mtab:hover { background: #33210f; }
.mtab label { font-size: 0.62em; color: #a3968a; }
.theme-dark .mtab label { color: #8f8880; }
.mtab image { color: #a3968a; }
.theme-dark .mtab image { color: #8f8880; }
.mtab-active, .mtab-active:hover {
    background: #ffffff;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.10);
}
.theme-dark .mtab-active, .theme-dark .mtab-active:hover {
    background: #2e2f34;
    box-shadow: 0 1px 3px rgba(0, 0, 0, 0.35);
}
.mtab-active label { color: #ff6a00; font-weight: 600; }
.mtab-active image { color: #ff6a00; }

/* ---- search field ---- */
.msearch {
    background: #eeeef2;
    border: 1px solid #e2e2e7;
    color: #111114;
    border-radius: 8px;
    margin: 0 2px 10px 2px;
    padding: 6px 12px;
    min-height: 44px;
    font-size: 1em;
}
.theme-dark .msearch {
    background: #25262a;
    border-color: #33343a;
    color: #f2f2f4;
}
.msearch:focus {
    border-color: #ff6a00;
    background: #eeeef2;
}
.theme-dark .msearch:focus {
    border-color: #ff6a00;
    background: #25262a;
}
.msearch image { color: #5f606a; }
.theme-dark .msearch image { color: #a2a3ab; }

/* ---- history list & cards ---- */
list.mlist, list.mlist row { background: transparent; }
list.mlist row { color: #111114; }
.theme-dark list.mlist row { color: #f2f2f4; }
list.mlist row:hover { background: transparent; }
row:selected { background: transparent; outline: none; }
row:selected label { color: #111114; }
.theme-dark row:selected label { color: #f2f2f4; }
.mcard {
    background: #f9f9fb;
    border: 1px solid #e2e2e7;
    border-radius: 8px;
    padding: 14px 14px 10px 14px;
}
.theme-dark .mcard {
    background: #1b1c1f;
    border-color: #33343a;
}
list.mlist row:hover .mcard {
    border-color: #ff6a00;
    background: #ffefe2;
}
.theme-dark list.mlist row:hover .mcard {
    border-color: #ff6a00;
    background: #1b1c1f;
}
list.mlist row:selected .mcard {
    background: #ffefe2;
    border-color: #ff6a00;
    box-shadow: inset 3px 0 0 #ff6a00;
}
.theme-dark list.mlist row:selected .mcard {
    background: #33210f;
    border-color: #ff6a00;
    box-shadow: inset 3px 0 0 #ff6a00;
}
.mtext { font-size: 0.92em; color: #111114; }
.theme-dark .mtext { color: #f2f2f4; }
.mmeta { font-size: 0.78em; color: #5f606a; }
.theme-dark .mmeta { color: #a2a3ab; }
.mbadge {
    font-size: 0.7em; font-weight: 600;
    color: #ff6a00;
    background: #ffefe2;
    border: 1px solid #ff6a00;
    border-radius: 999px;
    padding: 1px 8px;
}
.theme-dark .mbadge {
    color: #ffb27a;
    background: #33210f;
    border-color: rgba(255, 106, 0, 0.4);
}
.mbadge-image {
    color: #ff6a00;
    background: #ffefe2;
    border-color: #ff6a00;
}
.theme-dark .mbadge-image {
    color: #ffb27a;
    background: #33210f;
    border-color: rgba(255, 106, 0, 0.4);
}

/* ---- empty state ---- */
.mempty-glyph { font-size: 2em; color: #ff6a00; font-weight: 700; }
.mempty-title { font-weight: 700; font-size: 0.98em; }
.mempty-sub { font-size: 0.85em; color: #5f606a; }
.theme-dark .mempty-sub { color: #a2a3ab; }

/* ---- snippet grids (emoji / kaomoji / symbols) ---- */
.mcat-title {
    font-weight: 700; font-size: 0.72em;
    color: #5f606a;
    margin: 8px 0 4px 2px;
}
.theme-dark .mcat-title { color: #a2a3ab; }
button.memoji, button.mkaomoji, button.msymbol {
    background: transparent; border: 1px solid #e2e2e7; box-shadow: none;
    color: inherit;
    border-radius: 6px;
    min-width: 0; min-height: 0;
}
.theme-dark button.memoji, .theme-dark button.mkaomoji, .theme-dark button.msymbol {
    border-color: #33343a;
}
button.memoji { font-size: 1.3em; padding: 4px 6px; }
button.mkaomoji { font-size: 0.9em; padding: 4px 8px; }
button.msymbol { font-size: 1.05em; padding: 2px 10px; }
button.memoji:hover, button.mkaomoji:hover, button.msymbol:hover {
    border-color: #ff6a00;
    background: #ffefe2;
}
.theme-dark button.memoji:hover, .theme-dark button.mkaomoji:hover,
.theme-dark button.msymbol:hover {
    border-color: #ff6a00;
    background: #33210f;
}
button.memoji:focus, button.mkaomoji:focus, button.msymbol:focus {
    outline: none;
    box-shadow: 0 0 0 2px #ff6a00;
}

/* ---- scrollbars ---- */
.mpanel scrollbar { background: transparent; }
.mpanel scrollbar trough { background: transparent; }
.mpanel scrollbar slider {
    background: rgba(127, 127, 145, 0.35);
    border-radius: 999px;
    min-width: 7px; min-height: 24px;
}
.mpanel scrollbar slider:hover { background: #ff6a00; }

/* ---- preferences dialog ---- */
dialog.mavens-prefs {
    background: #f9f9fb;
    color: #111114;
}
dialog.mavens-prefs headerbar {
    background: #f9f9fb;
    color: #111114;
    border: none;
    box-shadow: none;
    padding: 10px 14px;
}
dialog.mavens-prefs headerbar .mbrand-sq {
    min-width: 34px; min-height: 34px;
    font-size: 1.05em;
    border-radius: 8px;
}
dialog.mavens-prefs .mpref-title {
    font-size: 1.05em;
    font-weight: 700;
    color: #111114;
}
dialog.mavens-prefs .mpref-sub {
    font-size: 0.8em;
    color: #5f606a;
}
dialog.mavens-prefs .mpref-scroll { background: transparent; }
dialog.mavens-prefs .mpref-sec {
    font-size: 0.76em;
    font-weight: 700;
    letter-spacing: 0.06em;
    color: #8f8880;
    margin: 0 4px 4px 4px;
}
dialog.mavens-prefs .mpref-card {
    background: #ffffff;
    border: 1px solid #e2e2e7;
    border-radius: 10px;
}
dialog.mavens-prefs .mpref-row { padding: 7px 12px; }
dialog.mavens-prefs .mpref-row-title {
    font-weight: 600;
    color: #111114;
}
dialog.mavens-prefs .mpref-row-desc {
    font-size: 0.82em;
    color: #5f606a;
}
dialog.mavens-prefs .mpref-sep {
    background: #ececf1;
    min-height: 1px;
    margin: 0;
}
dialog.mavens-prefs .mpref-size-x {
    color: #8f8880;
    padding: 0 2px;
}
dialog.mavens-prefs switch {
    background: #e2e2e7;
    border: none;
}
dialog.mavens-prefs switch:checked { background: #ff6a00; }
dialog.mavens-prefs switch slider {
    background: #ffffff;
    border-radius: 999px;
}
dialog.mavens-prefs spinbutton {
    background: #f2f2f5;
    color: #111114;
    border: 1px solid #e2e2e7;
    border-radius: 7px;
    padding: 2px 4px;
}
dialog.mavens-prefs spinbutton entry {
    background: transparent; color: #111114; border: none; padding: 0;
}
/* theme choice: two preview cards instead of radio buttons */
dialog.mavens-prefs .mpref-theme {
    background: transparent;
    border: none;
    padding: 0;
    box-shadow: none;
}
dialog.mavens-prefs .mpref-theme-box {
    background: #ffffff;
    border: 1px solid #e2e2e7;
    border-radius: 10px;
    padding: 7px;
}
dialog.mavens-prefs .mpref-theme:checked .mpref-theme-box {
    border: 2px solid #ff6a00;
    padding: 6px;
}
dialog.mavens-prefs .mpref-theme-label {
    font-size: 0.85em;
    font-weight: 600;
    color: #111114;
}
dialog.mavens-prefs .mpref-swatch {
    background: #f9f9fb;
    border: 1px solid #dcdce2;
    border-radius: 6px;
    padding: 5px;
}
dialog.mavens-prefs .mpref-swatch-bar {
    background: #ff6a00;
    border-radius: 3px;
    min-height: 6px;
}
dialog.mavens-prefs .mpref-swatch-line {
    background: #dcdce2;
    border-radius: 3px;
    min-height: 5px;
}
dialog.mavens-prefs .mpref-swatch.dark {
    background: #17181b;
    border-color: #0b0b0d;
}
dialog.mavens-prefs .mpref-swatch.dark .mpref-swatch-line { background: #3a3b40; }
dialog.mavens-prefs .mpref-foot {
    padding: 10px 14px;
    border-top: 1px solid #ececf1;
}
dialog.mavens-prefs .mpref-reset {
    background: transparent;
    border: none;
    box-shadow: none;
    color: #5f606a;
    font-size: 0.88em;
    padding: 4px 8px;
    border-radius: 7px;
}
dialog.mavens-prefs .mpref-reset:hover {
    background: #ffefe2;
    color: #ff6a00;
}
dialog.mavens-prefs button.suggested-action {
    background: #ff6a00;
    color: #ffffff;
    border: none;
    box-shadow: none;
    border-radius: 8px;
    padding: 0 16px;
    min-height: 30px;
}
dialog.mavens-prefs button:not(.suggested-action):hover {
    background: #eeeef2;
}
/* dark palette, mirroring the panel */
dialog.mavens-prefs.theme-dark {
    background: #17181b;
    color: #f2f2f4;
}
dialog.mavens-prefs.theme-dark headerbar {
    background: #17181b;
    color: #f2f2f4;
}
dialog.mavens-prefs.theme-dark .mpref-title { color: #f2f2f4; }
dialog.mavens-prefs.theme-dark .mpref-sub { color: #a2a3ab; }
dialog.mavens-prefs.theme-dark .mpref-sec { color: #8f8880; }
dialog.mavens-prefs.theme-dark .mpref-card,
dialog.mavens-prefs.theme-dark .mpref-theme-box {
    background: #1f2023;
    border-color: #2b2c31;
}
dialog.mavens-prefs.theme-dark .mpref-row-title { color: #f2f2f4; }
dialog.mavens-prefs.theme-dark .mpref-row-desc { color: #a2a3ab; }
dialog.mavens-prefs.theme-dark .mpref-sep {
    background: #2b2c31;
}
dialog.mavens-prefs.theme-dark .mpref-foot { border-top-color: #2b2c31; }
dialog.mavens-prefs.theme-dark .mpref-reset { color: #a2a3ab; }
dialog.mavens-prefs.theme-dark .mpref-reset:hover {
    background: #33210f;
    color: #ff6a00;
}
dialog.mavens-prefs.theme-dark .mpref-theme-label { color: #f2f2f4; }
dialog.mavens-prefs.theme-dark spinbutton {
    background: #25262a;
    color: #f2f2f4;
    border-color: #2b2c31;
}
dialog.mavens-prefs.theme-dark spinbutton entry { color: #f2f2f4; }
dialog.mavens-prefs.theme-dark switch { background: #3a3b40; }
dialog.mavens-prefs.theme-dark switch:checked { background: #ff6a00; }
dialog.mavens-prefs.theme-dark button:not(.suggested-action):hover {
    background: #25262a;
}
"""


def _uri_folder(uris) -> str:
    """The folder copied files live in ('' when unknown)."""
    if not uris:
        return ""
    try:
        first = urlparse(uris[0])
    except ValueError:
        return ""
    if first.scheme != "file":
        return uris[0]
    path = unquote(first.path).rstrip("/")
    return path.rsplit("/", 1)[0] or "/"


def _icon(*names: str) -> str:
    theme = Gtk.IconTheme.get_default()
    for name in names:
        if theme.has_icon(name):
            return name
    return names[-1]


def _relative_time(when: datetime) -> str:
    """'just now' / '5 min ago' / '2 h ago' / '3 d ago' / date."""
    now = datetime.now(tz=when.tzinfo)
    delta = (now - when).total_seconds()
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)} min ago"
    if delta < 86400:
        return f"{int(delta // 3600)} h ago"
    if delta < 7 * 86400:
        return f"{int(delta // 86400)} d ago"
    return when.strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# snippet grid pages (emoji / kaomoji / symbols)
# ---------------------------------------------------------------------------


class SnippetPage(Gtk.ScrolledWindow):
    def __init__(self, catalog: dict, on_activate: Callable[[str], None],
                 button_css: str, max_per_line: int = 8) -> None:
        super().__init__()
        self.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.set_vexpand(True)
        self._on_activate = on_activate
        self._search = ""

        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        column.set_margin_start(10)
        column.set_margin_end(10)
        column.set_margin_bottom(10)

        for category, entries in catalog.items():
            title = Gtk.Label(label=category, halign=Gtk.Align.START)
            title.get_style_context().add_class("mcat-title")
            column.pack_start(title, False, False, 0)

            grid = Gtk.FlowBox()
            grid.set_selection_mode(Gtk.SelectionMode.NONE)
            grid.set_max_children_per_line(max_per_line)
            grid.set_homogeneous(False)
            widgets = []
            for text, name in entries:
                btn = Gtk.Button(label=text)
                btn.set_relief(Gtk.ReliefStyle.NONE)
                btn.set_tooltip_text(name)
                btn.get_style_context().add_class(button_css)
                btn.connect("clicked", lambda _b, t=text: on_activate(t))
                grid.add(btn)
                widgets.append((btn, f"{text} {name}".lower()))
            column.pack_start(grid, False, False, 0)
            self._register_section(title, grid, widgets)
        self.add(column)
        column.show_all()

    def _register_section(self, title, grid, widgets) -> None:
        if not hasattr(self, "_sections"):
            self._sections = []
        self._sections.append((title, grid, widgets))

    def set_filter(self, query: str) -> None:
        self._search = query.strip().lower()
        for title, grid, widgets in self._sections:
            visible = 0
            for btn, haystack in widgets:
                match = not self._search or self._search in haystack
                btn.get_parent().set_visible(match)
                visible += match
            title.set_visible(visible > 0)
            grid.set_visible(visible > 0)
        if self._search:
            self._scroll_to_first_match()

    def _scroll_to_first_match(self) -> None:
        for _title, grid, widgets in self._sections:
            for btn, haystack in widgets:
                if self._search and self._search in haystack:
                    grid.scrollToItem(btn.get_parent(), True, False, 0.0)
                    btn.grab_focus()
                    return

    def focus_first_visible(self) -> bool:
        for _title, grid, widgets in self._sections:
            if not grid.get_visible():
                continue
            for btn, _h in widgets:
                if btn.get_parent().get_visible():
                    btn.grab_focus()
                    return True
        return False

    def activate_first_visible(self) -> bool:
        for _title, grid, widgets in self._sections:
            if not grid.get_visible():
                continue
            for btn, haystack in widgets:
                if btn.get_parent().get_visible():
                    btn.clicked()
                    return True
        return False


# ---------------------------------------------------------------------------
# history row
# ---------------------------------------------------------------------------


class ClipRow(Gtk.ListBoxRow):
    def __init__(self, item, on_pin: Callable[[str], None],
                 on_delete: Callable[[str], None],
                 get_pin_state: Optional[Callable[[str], bool]] = None,
                 on_removed: Optional[Callable[[int], None]] = None) -> None:
        super().__init__()
        self.item = item
        self._get_pin_state = get_pin_state
        self._on_removed = on_removed
        self._thumbnail: Optional[GdkPixbuf.Pixbuf] = None

        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        card.get_style_context().add_class("mcard")

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        content.set_hexpand(True)
        content.pack_start(self._build_preview(), True, True, 0)
        content.pack_start(self._build_meta(), False, False, 0)
        card.pack_start(content, True, True, 0)
        card.pack_end(self._build_actions(on_pin, on_delete), False, False, 0)

        self.add(card)
        self.show_all()

    def _build_preview(self) -> Gtk.Widget:
        if self.item.kind is ContentKind.IMAGE:
            return self._build_image()
        if self.item.kind is ContentKind.URI:
            return self._build_uris()
        return self._build_text()

    def _build_image(self) -> Gtk.Image:
        image = Gtk.Image.new_from_icon_name(
            _icon("image-x-generic-symbolic", "image-x-generic"),
            Gtk.IconSize.DIALOG,
        )
        image.set_halign(Gtk.Align.START)
        image.set_size_request(140, 80)
        self._thumb_widget = image
        # decode the real thumbnail when the pixbuf becomes available.
        # Scale preserving aspect ratio so wide screenshots stay readable
        # instead of being crushed into a fixed 220x110 box.
        try:
            loader = GdkPixbuf.PixbufLoader()
            loader.write(self.item.image_png or b"")
            loader.close()
            pixbuf = loader.get_pixbuf()
            if pixbuf is not None:
                w, h = pixbuf.get_width(), pixbuf.get_height()
                box_w, box_h = 220, 130
                if max(w, h) > max(box_w, box_h):
                    scale = min(box_w / w, box_h / h)
                    new_w = max(1, int(w * scale))
                    new_h = max(1, int(h * scale))
                    pixbuf = pixbuf.scale_simple(new_w, new_h,
                                                 GdkPixbuf.InterpType.BILINEAR)
            image.set_from_pixbuf(pixbuf)
        except Exception:  # noqa: BLE001 — stay graceful on bad PNGs
            pass
        return image

    def _build_text(self) -> Gtk.Label:
        text = self.item.text or ""
        label = Gtk.Label(label=text[:240])
        label.set_halign(Gtk.Align.START)
        label.set_valign(Gtk.Align.START)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_lines(3)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_xalign(0.0)
        label.set_width_chars(10)
        label.set_max_width_chars(34)
        label.get_style_context().add_class("mtext")
        return label

    def _build_uris(self) -> Gtk.Widget:
        """Copied files/folders: an icon, the item names and the folder."""
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        icon = Gtk.Image.new_from_icon_name(
            _icon("emblem-documents-symbolic", "folder-symbolic", "folder"),
            Gtk.IconSize.DND)
        icon.set_valign(Gtk.Align.CENTER)
        box.pack_start(icon, False, False, 0)
        column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        label = Gtk.Label(label=self.item.preview)
        label.set_halign(Gtk.Align.START)
        label.set_ellipsize(Pango.EllipsizeMode.END)
        label.set_max_width_chars(34)
        label.set_xalign(0.0)
        label.get_style_context().add_class("mtext")
        column.pack_start(label, False, False, 0)
        folder = _uri_folder(self.item.uris)
        if folder:
            sub = Gtk.Label(label=folder)
            sub.set_halign(Gtk.Align.START)
            sub.set_ellipsize(Pango.EllipsizeMode.START)
            sub.set_max_width_chars(34)
            sub.set_xalign(0.0)
            sub.get_style_context().add_class("mmeta")
            column.pack_start(sub, False, False, 0)
        box.pack_start(column, True, True, 0)
        return box

    def _build_meta(self) -> Gtk.Widget:
        kind = str(self.item.kind).split(".")[-1].lower()
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        row.set_valign(Gtk.Align.CENTER)

        badges = {"image": "image", "uri": "files"}
        if kind == "text" and getattr(self.item, "html", None):
            badges["text"] = "rich"
        if kind in badges:
            badge = Gtk.Label(label=badges[kind])
            badge.get_style_context().add_class("mbadge")
            if kind == "image":
                badge.get_style_context().add_class("mbadge-image")
            row.pack_start(badge, False, False, 0)

        ts = Gtk.Label(label=_relative_time(self.item.last_used_at))
        ts.get_style_context().add_class("mmeta")
        row.pack_start(ts, False, False, 0)
        return row

    def _build_actions(self, on_pin, on_delete) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        box.set_valign(Gtk.Align.START)
        pin_name = _icon("view-pin-symbolic", "starred-symbolic")
        self._pin_btn = Gtk.Button()
        self._pin_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._pin_btn.get_style_context().add_class("maicon")
        self._pin_btn.set_tooltip_text("Pin")
        self._sync_pin(pin_name)
        self._pin_btn.connect("clicked", lambda _b: self._pin_clicked(on_pin))
        del_btn = Gtk.Button.new_from_icon_name(
            _icon("user-trash-symbolic", "user-trash-full-symbolic",
                  "edit-delete-symbolic"),
            Gtk.IconSize.MENU,
        )
        del_btn.set_relief(Gtk.ReliefStyle.NONE)
        del_btn.get_style_context().add_class("maicon")
        del_btn.set_tooltip_text("Delete")
        del_btn.connect("clicked", lambda _b: self._delete_clicked(on_delete))
        box.pack_start(self._pin_btn, False, False, 0)
        box.pack_start(del_btn, False, False, 0)
        return box

    def _sync_pin(self, pin_name: str) -> None:
        pinned = self.item.pinned
        if self._get_pin_state is not None:
            state = self._get_pin_state(self.item.id)
            if state is not None:
                pinned = state  # the store is the source of truth
        self._pin_btn.set_tooltip_text("Unpin" if pinned else "Pin")
        # pinned shows the star filled, unpinned the pin silhouette
        icon = "starred-symbolic" if pinned else pin_name
        self._pin_btn.set_image(
            Gtk.Image.new_from_icon_name(_icon(icon, pin_name), Gtk.IconSize.MENU))
        if pinned:
            self._pin_btn.get_style_context().add_class("suggested-action")
        else:
            self._pin_btn.get_style_context().remove_class("suggested-action")

    def _pin_clicked(self, on_pin: Callable[[str], None]) -> None:
        on_pin(self.item.id)
        # ClipItem is frozen: the store is the source of truth, and
        # _sync_pin re-reads the flag via _get_pin_state.
        pin_name = _icon("view-pin-symbolic", "starred-symbolic")
        self._sync_pin(pin_name)

    def _delete_clicked(self, on_delete: Callable[[str], None]) -> None:
        on_delete(self.item.id)
        parent = self.get_parent()
        if isinstance(parent, Gtk.ListBox):
            parent.remove(self)
        if self._on_removed is not None:
            self._on_removed()


# ---------------------------------------------------------------------------
# main window
# ---------------------------------------------------------------------------


class PanelWindow(Gtk.ApplicationWindow):
    _SETTLING_MS = 600
    _POINTER_SAMPLE_MS = 120
    _DRAG_THRESHOLD_PX = 10
    # let the unmap reach the compositor before the clip is activated
    _ACTIVATE_DELAY_MS = 30

    def __init__(self, application, *, items: list, images: dict,
                 on_capture_now: Callable[[], None],
                 on_screenshot: Optional[Callable[[], None]] = None,
                 on_pin: Callable[[str], None],
                 on_delete: Callable[[str], None],
                 on_clear: Callable[[], None],
                 on_activate_item: Callable[[str], None],
                 on_activate_snippet: Callable[[str], None],
                 get_settings: Callable,
                 update_settings: Callable,
                 get_items: Optional[Callable[[], list]] = None,
                 get_pin_state: Optional[Callable[[str], bool]] = None,
                 focus=None,
                 **kwargs) -> None:
        super().__init__(application=application, title="Mavens Clipboard", **kwargs)
        self._on_capture_now = on_capture_now
        self._on_screenshot = on_screenshot
        self._get_items = get_items
        self._get_pin_state = get_pin_state
        self._on_pin = on_pin
        self._on_delete = on_delete
        self._on_clear = on_clear
        self._on_activate_item = on_activate_item
        self._on_activate_snippet = on_activate_snippet
        self._get_settings = get_settings
        self._update_settings = update_settings
        # X11 focus bookkeeping (focus.WindowFocus): remembers where the
        # user was before the panel opened and lets the daemon prove the
        # panel no longer has focus before it injects the paste.
        self._focus = focus

        current = get_settings()
        self.set_default_size(current.panel_width, current.panel_height)
        self.set_type_hint(Gdk.WindowTypeHint.DIALOG)
        self.set_skip_taskbar_hint(True)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_keep_above(True)

        # RGBA visual so the rounded corners stay transparent on X11.
        screen = self.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.set_visual(visual)
        self.set_app_paintable(True)
        self.get_style_context().add_class("mavens-panel")

        empty_titlebar = Gtk.Box()
        empty_titlebar.show()
        self.set_titlebar(empty_titlebar)

        provider = Gtk.CssProvider()
        provider.load_from_data(_CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_screen(
            screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        self._dialog_open = False
        self._press_at: Optional[tuple[float, float]] = None
        self._opened_at = 0
        self._pointer_samples: list = []
        self._pointer_watch = 0

        self._build_ui()
        self._connect_signals()
        self._rebuild(items)

    # -- UI construction -------------------------------------------------

    def _build_ui(self) -> None:
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        ctx = panel.get_style_context()
        ctx.add_class("mpanel")
        self._panel_box = panel
        self._apply_theme_class()

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        header.set_margin_top(14)
        header.set_margin_bottom(12)
        header.set_margin_start(8)
        header.set_margin_end(8)
        header.set_valign(Gtk.Align.CENTER)

        # brand mark + title (live item count sits under the title)
        brand = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        mark = Gtk.Label(label="M")
        mark.get_style_context().add_class("mbrand-sq")
        mark.set_valign(Gtk.Align.CENTER)
        brand.pack_start(mark, False, False, 0)
        names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        names.set_valign(Gtk.Align.CENTER)
        title = Gtk.Label(label="Mavens Clipboard", halign=Gtk.Align.START)
        title.get_style_context().add_class("mtitle")
        names.pack_start(title, False, False, 0)
        self._count_label = Gtk.Label(label="0 item(s)", halign=Gtk.Align.START)
        self._count_label.get_style_context().add_class("msub")
        names.pack_start(self._count_label, False, False, 0)
        brand.pack_start(names, False, False, 0)
        header.pack_start(brand, False, False, 0)

        # circular ⌘ hint, matching the design's header
        cmd_hint = Gtk.Label(label="\u2318")
        cmd_hint.get_style_context().add_class("mcmd")
        cmd_hint.set_halign(Gtk.Align.CENTER)
        cmd_hint.set_valign(Gtk.Align.CENTER)
        cmd_hint.set_tooltip_text(
            "Shortcuts: Ctrl+F filter · Ctrl+Tab cycle tabs · "
            "Alt+1–4 jump to tab · Del delete · Ctrl+P pin · Esc close"
        )
        header.pack_start(cmd_hint, False, False, 0)

        self._stack = Gtk.Stack()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_transition_duration(120)

        switcher = self._build_tab_bar()
        switcher.set_halign(Gtk.Align.START)
        switcher.set_valign(Gtk.Align.CENTER)
        header.pack_start(switcher, True, True, 0)

        close_btn = Gtk.Button.new_from_icon_name("window-close-symbolic",
                                                  Gtk.IconSize.MENU)
        close_btn.set_relief(Gtk.ReliefStyle.NONE)
        close_btn.get_style_context().add_class("micon")
        close_btn.set_tooltip_text("Close")
        close_btn.connect("clicked", lambda _b: self.hide())
        header.pack_end(close_btn, False, False, 0)

        self._prefs_btn = Gtk.Button.new_from_icon_name(
            "emblem-system-symbolic", Gtk.IconSize.MENU)
        self._prefs_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._prefs_btn.get_style_context().add_class("micon")
        self._prefs_btn.set_tooltip_text("Preferences")
        self._prefs_btn.connect("clicked", self._on_prefs)
        header.pack_end(self._prefs_btn, False, False, 0)

        self._clear_btn = Gtk.Button(label="Clear")
        self._clear_btn.set_relief(Gtk.ReliefStyle.NONE)
        self._clear_btn.get_style_context().add_class("mclear")
        self._clear_btn.set_tooltip_text("Remove everything except pinned items")
        self._clear_btn.connect("clicked", self._clear_clicked)
        header.pack_end(self._clear_btn, False, False, 0)

        if self._on_screenshot is not None:
            shot_btn = Gtk.Button.new_from_icon_name("camera-photo-symbolic",
                                                     Gtk.IconSize.MENU)
            shot_btn.set_relief(Gtk.ReliefStyle.NONE)
            shot_btn.get_style_context().add_class("micon")
            shot_btn.set_tooltip_text("Capture the screen into the history")
            shot_btn.connect("clicked", lambda _b: self._screenshot_clicked())
            header.pack_end(shot_btn, False, False, 0)

        panel.pack_start(header, False, False, 0)

        self._search = Gtk.SearchEntry(placeholder_text="Filter history")
        self._search.get_style_context().add_class("msearch")
        self._search.connect("search-changed", lambda _e: self._apply_search())
        panel.pack_start(self._search, False, False, 0)

        # history page
        self._list = Gtk.ListBox()
        self._list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._list.get_style_context().add_class("mlist")
        self._list.set_margin_start(10)
        self._list.set_margin_end(10)
        self._list.connect("row-activated", self._on_row_activated)
        self._list.set_filter_func(self._row_matches_search)

        self._empty = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                              spacing=4, halign=Gtk.Align.CENTER,
                              valign=Gtk.Align.CENTER)
        glyph = Gtk.Label(label="M")
        glyph.get_style_context().add_class("mempty-glyph")
        glyph.set_margin_top(14)
        glyph.set_margin_bottom(2)
        et = Gtk.Label(label="Nothing here yet")
        et.get_style_context().add_class("mempty-title")
        es = Gtk.Label(label="Copy something, or capture the screen")
        es.get_style_context().add_class("mempty-sub")
        self._empty.pack_start(glyph, False, False, 0)
        self._empty.pack_start(et, False, False, 0)
        self._empty.pack_start(es, False, False, 0)
        self._empty.show_all()

        history_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        history_box.set_vexpand(True)
        history_box.pack_start(self._list, True, True, 0)
        history_box.pack_start(self._empty, False, False, 0)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroller.set_vexpand(True)
        scroller.add(history_box)
        self._empty_widget = self._empty
        self._history_box = history_box

        self._emoji_page = SnippetPage(EMOJI, self._activate_snippet,
                                       "memoji", max_per_line=8)
        self._kaomoji_page = SnippetPage(KAOMOJI, self._activate_snippet,
                                         "mkaomoji", max_per_line=2)
        self._symbols_page = SnippetPage(SYMBOLS, self._activate_snippet,
                                         "msymbol", max_per_line=7)

        for name, title, page in (
            ("history", "History", scroller),
            ("emoji", "Emoji", self._emoji_page),
            ("kaomoji", "Kaomoji", self._kaomoji_page),
            ("symbols", "Symbols", self._symbols_page),
        ):
            self._stack.add_titled(page, name, title)

        self._stack.set_margin_bottom(8)
        self._stack.connect("notify::visible-child", self._on_page_changed)
        panel.pack_start(self._stack, True, True, 0)

        self.add(panel)
        panel.show_all()
        self._stack.set_visible_child_name("history")
        self._sync_tab_active()

    # -- tab bar --------------------------------------------------------

    def _build_tab_bar(self) -> Gtk.Box:
        """Icon + small grayed label per tab, inside a pill container."""
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        bar.get_style_context().add_class("mtabs")
        self._tab_buttons: list[Gtk.Button] = []

        for page_name, label, icon in (
            ("history", "History", "view-list-symbolic"),
            ("emoji", "Emoji", "face-smile-symbolic"),
            ("kaomoji", "Kaomoji", "face-cool-symbolic"),
            ("symbols", "Symbols", "input-keyboard-symbolic"),
        ):
            btn = Gtk.Button()
            btn.set_relief(Gtk.ReliefStyle.NONE)
            btn.get_style_context().add_class("mtab")
            btn.set_tooltip_text(label)
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                            spacing=1, halign=Gtk.Align.CENTER)
            img = Gtk.Image.new_from_icon_name(_icon(icon), Gtk.IconSize.MENU)
            img.set_pixel_size(18)
            lbl = Gtk.Label(label=label)
            inner.pack_start(img, False, False, 0)
            inner.pack_start(lbl, False, False, 0)
            btn.add(inner)
            btn.connect("clicked", lambda _b, p=page_name:
                        self._stack.set_visible_child_name(p))
            bar.pack_start(btn, False, False, 0)
            self._tab_buttons.append(btn)
        return bar

    def _sync_tab_active(self) -> None:
        """Highlight the tab button matching the visible stack page."""
        page_names = [self._stack.child_get_property(c, "name")
                      for c in self._stack.get_children()]
        name = self._stack.get_visible_child_name()
        for i, btn in enumerate(self._tab_buttons):
            if page_names[i] == name:
                btn.get_style_context().add_class("mtab-active")
            else:
                btn.get_style_context().remove_class("mtab-active")

    # -- UI construction end; behaviour below ---------------------------

    def _connect_signals(self) -> None:
        self.connect("key-press-event", self._on_key_press)
        self.connect("focus-out-event", self._on_focus_out)
        self.connect("delete-event", self._on_delete_event)
        self.connect("hide", self._on_hide)
        # On every open we are focused; capture the current clipboard a
        # moment later so focus has settled (this is the background-capture
        # path on compositors without data-control).
        self.connect("map", self._on_map)
        if self._focus is not None:
            self.connect("realize", self._on_realize)
        self._pending_capture = False
        if not hasattr(self, "_is_layer_surface"):
            self._connect_drag_to_move()

    def _on_realize(self, *_args) -> None:
        """Hand the focus tracker this window's X11 id, so a paste is
        never injected while the panel itself still has keyboard focus."""
        gdk_window = self.get_window()
        if gdk_window is None or self._focus is None:
            return
        try:
            self._focus.add_panel_window(gdk_window.get_xid())
        except Exception:  # noqa: BLE001 — tracking is best-effort
            log.debug("could not register the panel window", exc_info=True)

    def _on_map(self, *_args) -> None:
        if self._pending_capture:
            return
        self._pending_capture = True
        # defer past the focus grab so the selection event has arrived
        GLib.timeout_add(250, self._do_capture_on_open)

    def _do_capture_on_open(self) -> bool:
        self._pending_capture = False
        try:
            self._on_capture_now()
        except Exception:  # noqa: BLE001
            log.exception("capture-on-open failed")
        self._refresh_history()
        return False

    def _on_hide(self, *_args) -> None:
        self._stop_pointer_watch()

    def _connect_drag_to_move(self) -> None:
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK
                        | Gdk.EventMask.BUTTON_RELEASE_MASK
                        | Gdk.EventMask.BUTTON1_MOTION_MASK)
        self.connect("button-press-event", self._on_press)
        self.connect("motion-notify-event", self._on_motion)
        self.connect("button-release-event", self._on_release)

    def _on_press(self, _widget, event) -> bool:
        if event.button == 1:
            self._press_at = (event.x_root, event.y_root)
        return False  # never consume: clicks must reach rows and buttons

    def _on_motion(self, _widget, event) -> bool:
        if self._press_at is None:
            return False
        x0, y0 = self._press_at
        moved = max(abs(event.x_root - x0), abs(event.y_root - y0))
        if moved < self._DRAG_THRESHOLD_PX:
            return False
        self._press_at = None
        self.begin_move_drag(1, int(event.x_root), int(event.y_root),
                             event.time)
        return True

    def _on_release(self, _widget, _event) -> bool:
        self._press_at = None
        return False

    def _apply_theme_class(self) -> None:
        """Apply the light/dark panel palette chosen in Settings."""
        ctx = self._panel_box.get_style_context()
        if self._get_settings().theme == "dark":
            ctx.add_class("theme-dark")
        else:
            ctx.remove_class("theme-dark")

    # -- history list -----------------------------------------------------

    def _rebuild(self, items: list) -> None:
        for child in self._list.get_children():
            self._list.remove(child)
        for item in items:
            row = ClipRow(item, self._on_pin, self._on_delete,
                          get_pin_state=self._get_pin_state,
                          on_removed=self._row_removed)
            row.set_margin_bottom(6)
            self._list.add(row)
        self._list.show_all()
        self._sync_list_state(len(items))

    def _row_removed(self) -> None:
        """A row was deleted in place — refresh the pill/empty hint."""
        self._sync_list_state(len(self._list.get_children()))

    def _sync_list_state(self, count: int) -> None:
        """Keep the header count label and the empty-state hint in sync
        with the history list."""
        self._count_label.set_text(f"{count} item(s)")
        self._empty_widget.set_visible(count == 0)
        self._list.set_visible(count > 0)

    def _refresh_history(self) -> None:
        """Re-read the history list so freshly added items (background
        captures, screenshots) show up without reopening the panel."""
        if self._get_items is None:
            return
        self._rebuild(self._get_items())

    def _screenshot_clicked(self) -> None:
        if self._on_screenshot is None:
            return
        # Screenshot.capture() blocks while it busy-waits on the portal
        # response, so refresh the rows only once that call has returned.
        self._on_screenshot()
        GLib.timeout_add(200, lambda: self._refresh_history() or False)

    def _clear_clicked(self, _btn=None) -> None:
        # GTK passes the button to "clicked"; without the parameter the
        # handler raised TypeError and the clear silently did nothing.
        self._on_clear()
        self._refresh_history()

    def _row_matches_search(self, row) -> bool:
        q = self._search.get_text().strip()
        if not q:
            return True
        text = getattr(row.item, "text", None) or ""
        return q.lower() in text.lower()

    def _apply_search(self) -> None:
        self._list.invalidate_filter()
        page = self._stack.get_visible_child_name()
        if page == "history":
            first = next((r for r in self._list.get_children()
                          if self._row_matches_search(r)), None)
            if first is not None:
                self._list.select_row(first)
        elif page == "emoji":
            self._emoji_page.set_filter(self._search.get_text())
        elif page == "kaomoji":
            self._kaomoji_page.set_filter(self._search.get_text())
        elif page == "symbols":
            self._symbols_page.set_filter(self._search.get_text())

    def _on_page_changed(self, _stack, _param) -> None:
        name = self._stack.get_visible_child_name()
        self._clear_btn.set_visible(name == "history")
        labels = {"history": "History", "emoji": "Emoji",
                  "kaomoji": "Kaomoji", "symbols": "Symbols"}
        page_title = labels.get(name, name.title())
        self._search.set_placeholder_text(f"Filter {page_title.lower()}")
        self._sync_tab_active()
        self._apply_search()

    # -- behaviour ---------------------------------------------------------

    def present_panel(self) -> None:
        # new copies may have arrived while the panel was closed
        self._refresh_history()
        self._search.set_text("")
        self._apply_search()
        self._stack.set_visible_child_name("history")
        # pick up theme changes made in Preferences while the panel was closed
        self._apply_theme_class()
        self._opened_at = GLib.get_monotonic_time()
        self._start_pointer_watch()
        # Where is the user coming from? Read it BEFORE we take focus:
        # this is the window a paste has to go back to.
        if self._focus is not None:
            self._focus.remember_target()
        # Show the panel FIRST so Super+V feels instant; the clipboard
        # read is deferred (it can block the main thread waiting on a
        # slow selection owner). Reuses the map-handler's capture guard.
        self.present()
        self._search.grab_focus()
        if not self._pending_capture:
            self._pending_capture = True
            GLib.idle_add(self._do_capture_on_open)

    def toggle(self) -> None:
        if self.is_visible():
            self.hide()
        else:
            self.present_panel()

    # -- dismiss logic (pointer proximity, no timers) ---------------------

    def _start_pointer_watch(self) -> None:
        if self._pointer_watch:
            return
        self._pointer_samples.clear()
        self._pointer_watch = GLib.timeout_add(
            self._POINTER_SAMPLE_MS, self._sample_pointer)

    def _stop_pointer_watch(self, *_args) -> None:
        if self._pointer_watch:
            GLib.source_remove(self._pointer_watch)
            self._pointer_watch = 0

    def _sample_pointer(self) -> bool:
        self._pointer_samples.append(self.get_pointer())
        if len(self._pointer_samples) > 3:
            self._pointer_samples.pop(0)
        return True

    def _pointer_recently_over_panel(self) -> bool:
        if not self._pointer_samples:
            return False
        slack = 24
        w, h = self.get_size()
        return any(
            -slack <= px <= w + slack and -slack <= py <= h + slack
            for px, py in self._pointer_samples
        )

    def _within_settling_window(self) -> bool:
        return (GLib.get_monotonic_time() - self._opened_at) < \
            self._SETTLING_MS * 1000

    def _on_focus_out(self, _widget, _event) -> bool:
        if self._dialog_open:
            return False
        if self._within_settling_window():
            return False
        if self._pointer_recently_over_panel():
            return False
        self.hide()
        return False

    def _on_delete_event(self, _widget, _event) -> bool:
        self.hide()
        return True

    # -- callbacks ---------------------------------------------------------

    def _on_row_activated(self, _list, row) -> None:
        # Hand keyboard focus back FIRST. The daemon then publishes the
        # clip and only presses Ctrl+V once focus has demonstrably left
        # our windows (see app.py).
        self.hide()
        GLib.timeout_add(self._ACTIVATE_DELAY_MS, self._deferred_activate,
                         row.item.id)

    def _activate_snippet(self, text: str) -> None:
        """A snippet is pasted into the app the user came from, exactly
        like a clip — never into the panel that is still showing it."""
        self.hide()
        GLib.timeout_add(self._ACTIVATE_DELAY_MS, self._deferred_snippet, text)

    def _deferred_activate(self, clip_id: str) -> bool:
        try:
            self._on_activate_item(clip_id)
        except Exception:  # noqa: BLE001
            log.exception("failed to activate clip %s", clip_id)
        return False

    def _deferred_snippet(self, text: str) -> bool:
        try:
            self._on_activate_snippet(text)
        except Exception:  # noqa: BLE001
            log.exception("failed to activate snippet")
        return False

    def _on_prefs(self, _btn) -> None:
        self._dialog_open = True
        try:
            dialog = PreferencesDialog(self, self._get_settings,
                                       self._update_settings)
            dialog.run_and_apply()
        finally:
            self._dialog_open = False
        self.present_panel()

    def _on_key_press(self, _widget, event) -> bool:
        keyval = event.keyval
        if keyval == Gdk.KEY_Escape:
            self.hide()
            return True
        ctrl = event.state & Gdk.ModifierType.CONTROL_MASK
        shift = event.state & Gdk.ModifierType.SHIFT_MASK
        if keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab) and ctrl:
            return self._cycle_page(backwards=bool(shift))
        if keyval == Gdk.KEY_Page_Down and ctrl:
            return self._cycle_page()
        if keyval == Gdk.KEY_Page_Up and ctrl:
            return self._cycle_page(backwards=True)
        if event.state & Gdk.ModifierType.MOD1_MASK and Gdk.KEY_1 <= keyval <= Gdk.KEY_4:
            return self._jump_to_page(keyval - Gdk.KEY_1)

        page = self._stack.get_visible_child_name()
        if keyval == Gdk.KEY_Down and self._search.has_focus():
            if page == "history":
                self._list.grab_focus()
                return True
            return self._snippet_page(page).focus_first_visible()
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            if page == "history":
                row = self._list.get_selected_row()
                if row is not None:
                    self._on_row_activated(self._list, row)
                return True
            if self._search.has_focus():
                return self._snippet_page(page).activate_first_visible()
            return False
        if page == "history":
            if keyval == Gdk.KEY_Delete and not self._search.has_focus():
                row = self._list.get_selected_row()
                if row is not None:
                    self._on_delete(row.item.id)
                return True
            if keyval in (Gdk.KEY_p, Gdk.KEY_P) and ctrl:
                row = self._list.get_selected_row()
                if row is not None:
                    self._on_pin(row.item.id)
                return True
        return False

    def _snippet_page(self, name: str) -> SnippetPage:
        return {"emoji": self._emoji_page, "kaomoji": self._kaomoji_page,
                "symbols": self._symbols_page}[name]

    def _visible_page_names(self) -> list:
        return [self._stack.child_get_property(c, "name")
                for c in self._stack.get_children() if c.get_visible()]

    def _cycle_page(self, backwards: bool = False) -> bool:
        names = self._visible_page_names()
        current = self._stack.get_visible_child_name()
        if current in names:
            step = -1 if backwards else 1
            self._stack.set_visible_child_name(
                names[(names.index(current) + step) % len(names)])
            return True
        return False

    def _jump_to_page(self, index: int) -> bool:
        names = self._visible_page_names()
        if index < len(names):
            self._stack.set_visible_child_name(names[index])
            return True
        return False


class PreferencesDialog(Gtk.Dialog):
    """The settings window.

    Grouped cards with a description per setting, a theme *preview* that
    applies as you click, and every stored setting reachable (the panel
    size and the per-item cap used to be CLI-only).
    """

    def __init__(self, parent, get_settings, update_settings) -> None:
        super().__init__(title="Preferences", transient_for=parent,
                         modal=True, use_header_bar=True)
        self.get_style_context().add_class("mavens-prefs")
        self._get_settings = get_settings
        self._update_settings = update_settings
        self._current = get_settings()

        self.set_default_size(580, 660)
        self.add_button("Cancel", Gtk.ResponseType.CANCEL)
        save_btn = self.add_button("Save", Gtk.ResponseType.OK)
        save_btn.get_style_context().add_class("suggested-action")
        self.set_default_response(Gtk.ResponseType.OK)

        header = self.get_header_bar()
        header.set_show_close_button(True)
        title_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        mark = Gtk.Label(label="M")
        mark.get_style_context().add_class("mbrand-sq")
        mark.set_width_chars(2)
        titles = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        titles.pack_start(Gtk.Label(label="Preferences",
                                    halign=Gtk.Align.START), False, False, 0)
        sub = Gtk.Label(label="Mavens Clipboard", halign=Gtk.Align.START)
        sub.get_style_context().add_class("mpref-sub")
        titles.pack_start(sub, False, False, 0)
        title_box.pack_start(mark, False, False, 0)
        title_box.pack_start(titles, True, True, 0)
        header.set_custom_title(title_box)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=9)
        body.set_margin_top(16)
        body.set_margin_bottom(16)
        body.set_margin_start(16)
        body.set_margin_end(16)

        self._max_items = self._spin(current=self._current.max_items,
                                     low=1, high=1000, step=1, chars=5)
        item_bytes_box = self._size_spin(self._current.max_item_bytes)
        body.pack_start(self._section("History", [
            self._row("Items kept",
                      "Oldest unpinned clips go first.",
                      self._max_items),
            self._row("Item size limit",
                      "Counted in MB — clips larger than this are not stored.",
                      item_bytes_box),
        ]), False, False, 0)

        self._capture = self._switch(self._current.capture_images)
        body.pack_start(self._section("Capture", [
            self._row("Remember images",
                      "Keep copied images and screenshots.",
                      self._capture),
        ]), False, False, 0)

        self._paste = self._switch(self._current.auto_paste)
        body.pack_start(self._section("Paste", [
            self._row("Paste on select",
                      "Send Ctrl+V to the app you used.",
                      self._paste),
        ]), False, False, 0)

        body.pack_start(self._section("Appearance", [
            self._row("Theme", "Applies to the panel and this window.",
                      self._theme_chooser(self._current.theme)),
            self._row("Panel size", "Width by height, in pixels.",
                      self._panel_size(self._current.panel_width,
                                       self._current.panel_height)),
        ]), False, False, 0)

        # No ScrolledWindow: its minimum height would be the whole content,
        # which pushes the footer below the window. The content fits.
        self.get_content_area().pack_start(body, True, True, 0)

        foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        foot.get_style_context().add_class("mpref-foot")
        reset = Gtk.Button(label="Reset to defaults")
        reset.get_style_context().add_class("mpref-reset")
        reset.connect("clicked", lambda _b: self._reset())
        foot.pack_start(reset, False, False, 0)
        self.get_content_area().pack_end(foot, False, False, 0)

        self._apply_theme(self._current.theme)
        self.show_all()

    # -- building blocks ---------------------------------------------------

    @staticmethod
    def _section(title: str, rows) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        label = Gtk.Label(label=title.upper(), halign=Gtk.Align.START)
        label.get_style_context().add_class("mpref-sec")
        box.pack_start(label, False, False, 0)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        card.get_style_context().add_class("mpref-card")
        for index, row in enumerate(rows):
            if index:
                sep = Gtk.Box()
                sep.get_style_context().add_class("mpref-sep")
                card.pack_start(sep, False, False, 0)
            card.pack_start(row, False, False, 0)
        box.pack_start(card, False, False, 0)
        return box

    @staticmethod
    def _row(title: str, description: str, control) -> Gtk.Box:
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.get_style_context().add_class("mpref-row")
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        heading = Gtk.Label(label=title, halign=Gtk.Align.START)
        heading.get_style_context().add_class("mpref-row-title")
        text.pack_start(heading, False, False, 0)
        desc = Gtk.Label(label=description, halign=Gtk.Align.START,
                         wrap=True, max_width_chars=34)
        # Without a width request GTK computes a wrapped label's *minimum*
        # height at the width of its longest word, which makes the whole
        # dialog grow and pushes the footer off screen.
        desc.set_size_request(214, -1)
        desc.get_style_context().add_class("mpref-row-desc")
        text.pack_start(desc, False, False, 0)
        row.pack_start(text, True, True, 0)
        control.set_valign(Gtk.Align.CENTER)
        row.pack_end(control, False, False, 0)
        return row

    @staticmethod
    def _spin(*, current, low, high, step, chars: int) -> Gtk.SpinButton:
        spin = Gtk.SpinButton.new_with_range(low, high, step)
        spin.set_value(current)
        spin.set_width_chars(chars)
        return spin

    def _size_spin(self, max_item_bytes: int) -> Gtk.Box:
        """The stored value is bytes; the setting is offered and shown in
        whole MB, with the unit named on the row so there is no guessing."""
        spin = self._spin(current=max(1, max_item_bytes // (1 << 20)),
                          low=1, high=64, step=1, chars=4)
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        box.pack_start(spin, False, False, 0)
        unit = Gtk.Label(label="MB")
        unit.get_style_context().add_class("mpref-size-x")
        unit.set_valign(Gtk.Align.CENTER)
        box.pack_start(unit, False, False, 0)
        self._item_bytes = spin
        return box

    def _switch(self, active: bool) -> Gtk.Switch:
        switch = Gtk.Switch(halign=Gtk.Align.START)
        switch.set_active(active)
        return switch

    def _theme_chooser(self, theme: str) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._theme_dark = Gtk.RadioButton.new(None)
        self._theme_light = Gtk.RadioButton.new_from_widget(self._theme_dark)
        for button, name, dark in ((self._theme_light, "Light", False),
                                   (self._theme_dark, "Dark", True)):
            button.set_mode(False)                 # the card is the indicator
            button.set_active((theme == "dark") == dark)
            button.get_style_context().add_class("mpref-theme")
            inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            inner.get_style_context().add_class("mpref-theme-box")
            swatch = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            swatch.get_style_context().add_class("mpref-swatch")
            swatch.set_size_request(40, 28)
            if dark:
                swatch.get_style_context().add_class("dark")
            bar = Gtk.Box()
            bar.get_style_context().add_class("mpref-swatch-bar")
            swatch.pack_start(bar, False, False, 0)
            line = Gtk.Box()
            line.get_style_context().add_class("mpref-swatch-line")
            swatch.pack_start(line, False, False, 0)
            inner.pack_start(swatch, False, False, 0)
            label = Gtk.Label(label=name)
            label.get_style_context().add_class("mpref-theme-label")
            label.set_valign(Gtk.Align.CENTER)
            inner.pack_start(label, False, False, 0)
            button.add(inner)
            button.connect("toggled", self._theme_toggled)
            box.pack_start(button, False, False, 0)
        return box

    def _panel_size(self, width: int, height: int) -> Gtk.Box:
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._panel_w = self._spin(current=width, low=250, high=1600,
                                   step=10, chars=3)
        self._panel_h = self._spin(current=height, low=250, high=1200,
                                   step=10, chars=3)
        cross = Gtk.Label(label="×")
        cross.get_style_context().add_class("mpref-size-x")
        box.pack_start(self._panel_w, False, False, 0)
        box.pack_start(cross, False, False, 0)
        box.pack_start(self._panel_h, False, False, 0)
        return box

    # -- behaviour ---------------------------------------------------------

    def _theme_toggled(self, _button) -> None:
        # Preview immediately; Cancel simply leaves the saved value alone.
        self._apply_theme("dark" if self._theme_dark.get_active() else "light")

    def _apply_theme(self, theme: str) -> None:
        ctx = self.get_style_context()
        if theme == "dark":
            ctx.add_class("theme-dark")
        else:
            ctx.remove_class("theme-dark")

    def _reset(self) -> None:
        """Put the defaults back into the form; nothing is saved until Save."""
        import dataclasses

        defaults = dataclasses.replace(self._current, max_items=50,
                                       max_item_bytes=4 * 1024 * 1024,
                                       capture_images=True, auto_paste=True,
                                       panel_width=700, panel_height=580,
                                       theme="dark")
        self._max_items.set_value(defaults.max_items)
        self._item_bytes.set_value(defaults.max_item_bytes // (1 << 20))
        self._capture.set_active(defaults.capture_images)
        self._paste.set_active(defaults.auto_paste)
        self._panel_w.set_value(defaults.panel_width)
        self._panel_h.set_value(defaults.panel_height)
        (self._theme_dark if defaults.theme == "dark"
         else self._theme_light).set_active(True)

    def _build_settings(self):
        """The settings as the form currently stands (nothing is saved)."""
        import dataclasses

        return dataclasses.replace(
            self._current,
            max_items=int(self._max_items.get_value()),
            max_item_bytes=int(self._item_bytes.get_value()) * (1 << 20),
            capture_images=self._capture.get_active(),
            auto_paste=self._paste.get_active(),
            panel_width=int(self._panel_w.get_value()),
            panel_height=int(self._panel_h.get_value()),
            theme="dark" if self._theme_dark.get_active() else "light",
        )

    def run_and_apply(self) -> None:
        if self.run() == Gtk.ResponseType.OK:
            self._update_settings(self._build_settings())
        self.destroy()
