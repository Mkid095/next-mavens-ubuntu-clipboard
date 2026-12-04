"""Mavens Clipboard — a Windows-style clipboard manager for Ubuntu.

Components:
- `mavens-clipwatch` (C): one persistent Wayland process holding the
  clipboard connection; no per-read spawning.
- history: SQLite store with Windows semantics (dedup, pin, caps).
- panel: GTK 3 Super+V flyout (history + emoji/kaomoji/symbols tabs).
- paste: write-back via clipwatch + Ctrl+V injection via ydotool.
"""

__version__ = "0.1.0"
