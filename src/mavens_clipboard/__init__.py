"""Mavens Clipboard — a Windows-style clipboard manager for Ubuntu.

Components:
- history: SQLite store with Windows semantics (dedup, pin, caps) for
  text, rich text, images and copied files/folders.
- panel: GTK 3 Super+V flyout (history + emoji/kaomoji/symbols tabs).
- x11clip: native, multi-target owner of the X11 CLIPBOARD (in-process).
- paste: publishes a clip there and presses Ctrl+V via ydotool, but only
  once keyboard focus has left the panel (`focus.WindowFocus`).
- `mavens-clipwatch` (C): legacy Wayland helper. Mutter never lets a
  background client set the Wayland clipboard, so the daemon no longer
  relies on it; it is still built by `scripts/install.sh`.
"""

__version__ = "0.2.0"
