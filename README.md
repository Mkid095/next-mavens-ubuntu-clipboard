# Mavens Clipboard

A persistent, Windows-style clipboard manager for **Ubuntu / GNOME on Wayland**.
It runs in the background, records everything you copy (text *and* images), and
lets you re-paste any item on demand — including images and screenshots — with
a clean, keyboard-driven flyout panel.

Unlike the stock GNOME clipboard, Mavens Clipboard:

- keeps a **persistent history** (SQLite) that survives reboots,
- deduplicates re-copies (the same value bubbles to the top, never duplicated),
- stores **images and full-screen screenshots** inline,
- **pins** important items so they are never evicted,
- **auto-pastes** the item you pick straight into the focused app with a real
  `Ctrl+V` — text, rich text, images, and copied files/folders all arrive in
  their native formats, exactly as if the user had pressed the shortcut.

The panel is summoned with **<kbd>Super</kbd>+<kbd>V</kbd>** and shows four tabs
— *History*, *Emoji*, *Kaomoji*, *Symbols* — with search, pinning, and a live
item count.

## Screenshots

The panel ships in two palettes — switch between them in ⚙ Preferences →
**Panel theme**:

<table>
<tr>
<td align="center"><strong>Light</strong></td>
<td align="center"><strong>Dark</strong></td>
</tr>
<tr>
<td><img src="light.png" width="420" alt="Mavens Clipboard panel, light theme"></td>
<td><img src="dark.png" width="420" alt="Mavens Clipboard panel, dark theme"></td>
</tr>
</table>

---

## How it works

The trickiest part of this project is that **a background client on a Wayland
desktop cannot read the live clipboard** — the Wayland compositor only delivers
clipboard *offers* to the client that currently has focus. The app sidesteps
that with three cooperating pieces:

1. **Background capture** — the daemon's GTK stack runs on the **X11/XWayland
   backend** and polls the X11 `CLIPBOARD` selection in-process every ~1.5 s.
   Every app's `Ctrl+C` lands there, no focus required, no spawned processes.
   (`src/mavens_clipboard/capture.py`)

2. **Native clipboard ownership** — re-pasting does not type anything. The
   daemon owns the X11 `CLIPBOARD` selection itself (a small 1×1 window
   answering `SelectionRequest` on the main loop) and offers every flavour the
   item has: `UTF8_STRING`/`text/plain` for text, `text/html` for rich text,
   `image/png` for images, and `text/uri-list` plus
   `x-special/gnome-copied-files` for files and folders. GNOME's compositor
   mirrors that offer to the focused Wayland app, so a Wayland-native app
   receives the real data — files stay files, never path text.
   (`src/mavens_clipboard/x11clip.py`)

   > The old `mavens-clipwatch` helper is still built and installed, but the
   > daemon no longer uses it: Mutter only lets the **keyboard-focused** client
   > set the Wayland clipboard, so the helper's write was always cancelled.

3. **Screenshot capture** — whole-screen shots are grabbed through the
   `xdg-desktop-portal` *Screenshot* portal (the compositor does the pixel
   work), so the app never needs its own graphics stack. (`screenshot.py`)

History is stored in a **SQLite** database with Windows semantics:
dedup-by-content-hash, a cap on unpinned items, a per-item byte cap, and pinned
entries that are never evicted. (`history.py`)

Re-pasting is a **genuine `Ctrl+V`**, exactly what the user would press: the
panel hides first, the daemon publishes the item, waits until the compositor has
announced the offer to the focused app (and until focus has settled on a real
target window), then injects `Ctrl+V` with `ydotool` and verifies that the app
actually read the data. If there is no valid target — the panel itself, a
dialog of ours, a window that closed — the paste is skipped rather than sent
somewhere unexpected. (`src/mavens_clipboard/paste.py`, `focus.py`)

---

## Repository layout

```
.
├── pyproject.toml          # Python package + the `mavens-clipboard` entry point
├── src/mavens_clipboard/   # the Python package (daemon + panel + store)
│   ├── app.py              # daemon, D-Bus single-instance, CLI commands
│   ├── panel.py            # GTK 3 flyout panel + preferences dialog
│   ├── history.py          # SQLite store (dedup, pin, caps)
│   ├── capture.py          # background X11 clipboard poller
│   ├── clipwatch.py        # client for the (now unused) Wayland helper
│   ├── focus.py            # X11 focus bookkeeping: where the user came from
│   ├── paste.py            # native clipboard owner + Ctrl+V paste pipeline
│   ├── x11clip.py          # native multi-flavour X11 CLIPBOARD owner
│   ├── screenshot.py       # Screenshot-portal capture
│   ├── settings.py         # JSON settings store
│   └── catalog.py          # emoji / kaomoji / symbol snippets
├── c/
│   ├── mavens-clipwatch.c  # the persistent Wayland clipboard helper
│   ├── mavens-xclip.c      # (auxiliary) X11 selection tool
│   └── xdclip_diag.c       # (auxiliary) diagnostics
├── data/mavens-clipboard.service   # systemd user unit
└── scripts/install.sh       # one-shot installer (build + install + service + keybind)
```

> The C helper and its `c/bin/` builds, `__pycache__/` and `*.egg-info/` are
> build artifacts and are git-ignored. `scripts/install.sh` rebuilds the helper
> from source each time.

---

## Requirements

| Dependency | Why |
|---|---|
| **Ubuntu 22.04+ / GNOME on Wayland** | target desktop |
| **Python 3.10+** | the package (tested on 3.14) |
| **PyGObject / `gi` (GTK 3)** | the panel and clipboard stack (`gir1.2-gtk-3.0`) |
| **`gcc` + Wayland dev headers** | to build the `clipwatch` helper (`libwayland-client-dev`) |
| **`wayland-client` (pkg-config)** | build flag for the helper |
| **`ydotool`** | paste injection (auto-paste needs the `ydotool` daemon running) |
| **`systemd` (user sessions)** | the background daemon runs as a user service |

Most are preinstalled or trivial on a stock Ubuntu GNOME install:

```bash
sudo apt install \
    python3 python3-venv python3-gi gir1.2-gtk-3.0 \
    gcc pkg-config libwayland-client-dev ydotool
```

For **auto-paste** to reach apps running as a different user / with elevated
privileges, the `ydotool` daemon must be running (it uses the root-owned
`/run/ydotool_socket`). The install script points the daemon at that socket;
start the service with `sudo ydotoold` if auto-paste doesn't reach the target
window.

---

## Installation

Clone the repository, then run the installer. It does everything in one shot:

```bash
git clone https://github.com/Mkid095/next-mavens-ubuntu-clipboard.git
cd next-mavens-ubuntu-clipboard
bash scripts/install.sh
```

What `install.sh` does:

1. **Builds the C helper** — compiles `c/mavens-clipwatch.c` into
   `~/.local/share/mavens-clipboard/clipwatch` (and kills any stray instance).
2. **Installs the Python package** into a dedicated venv at
   `~/.local/share/mavens-clipboard/venv` and drops a wrapper at
   `~/.local/bin/mavens-clipboard` (the wrapper exports the `ydotool` socket
   path).
3. **Installs the systemd user service** `mavens-clipboard.service` and starts it.
4. **Grants Screenshot-portal permission** so non-interactive screen captures
   are allowed.
5. **Binds <kbd>Super</kbd>+<kbd>V</kbd>** to the panel (freeing it from the
   notification list if it was in use).

If a GUI session is available the service starts immediately; otherwise it
starts automatically at your next login.

You can verify the daemon is running:

```bash
systemctl --user status mavens-clipboard.service
```

---

## Usage

Press **<kbd>Super</kbd>+<kbd>V</kbd>** (or run `mavens-clipboard toggle`) to
show / hide the panel.

### In the panel

| Action | How |
|---|---|
| Open / close the panel | <kbd>Super</kbd>+<kbd>V</kbd>, the ✕ button, or <kbd>Esc</kbd> |
| Pick an item (paste it) | click the card, or select it and press <kbd>Enter</kbd> |
| Filter the active tab | click the search field (<kbd>Ctrl</kbd>+<kbd>F</kbd>) |
| Switch tabs | click a tab, or <kbd>Ctrl</kbd>+<kbd>Tab</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Tab</kbd> / <kbd>Ctrl</kbd>+<kbd>PgDn</kbd> · <kbd>PgUp</kbd> |
| Jump to a tab | <kbd>Alt</kbd>+<kbd>1</kbd>–<kbd>4</kbd> |
| Pin / unpin the selected item | the pin button, or <kbd>Ctrl</kbd>+<kbd>P</kbd> |
| Delete the selected item | the trash button, or <kbd>Delete</kbd> |
| Clear history (keeps pinned) | **Clear** in the header (History tab only) |
| Capture a screenshot into history | the camera button in the header |
| Change settings | the ⚙ gear → Preferences |

### The four tabs

- **History** — your recorded clips, newest first (pinned float to the top).
  Each card shows a text preview or image thumbnail, a `Text`/`Image` badge,
  and a relative timestamp.
- **Emoji / Kaomoji / Symbols** — curated snippets; click one to insert/copy it
  straight into the focused app.

### Preferences

The ⚙ gear opens the settings dialog: grouped cards, each setting with a
one-line explanation, and every stored setting reachable.

| Group | Setting | What it does |
|---|---|---|
| History | **Items kept** | unpinned clips are dropped oldest-first past this count |
| History | **Item size limit** | clips larger than this are not stored |
| Capture | **Remember images** | keep copied images and screenshots |
| Paste | **Paste on select** | send a real `Ctrl+V` to the app you picked from |
| Appearance | **Theme** | Light or Dark, previewed the moment you click |
| Appearance | **Panel size** | width × height in pixels |

**Reset to defaults** puts the defaults back into the form; nothing is written
until **Save**, so **Cancel** (or <kbd>Esc</kbd>) leaves the saved settings
alone. The dialog follows the chosen theme, dark included.

---

## Command-line interface

The `mavens-clipboard` binary (on `PATH` via `~/.local/bin`) is both the daemon
and a CLI. With no arguments it starts the daemon in the foreground; later
invocations poke the running single-instance daemon over D-Bus.

| Command | Effect |
|---|---|
| `mavens-clipboard` | run the daemon in the foreground |
| `mavens-clipboard toggle` | show / hide the panel (what <kbd>Super</kbd>+<kbd>V</kbd> does) |
| `mavens-clipboard list` | print the current history to stdout |
| `mavens-clipboard clear` | remove all unpinned items |
| `mavens-clipboard paste <id-prefix>` | copy + paste the matching item |
| `mavens-clipboard config` | print all settings |
| `mavens-clipboard config <key> <value>` | set a single setting |
| `mavens-clipboard import <winclip.db>` | one-time import of a WinClip history DB |
| `mavens-clipboard quit` | stop the running daemon |

### Settings keys

```
max_items        int   # unpinned history cap        (default 50)
max_item_bytes   int   # per-item size cap           (default 4 MiB)
capture_images   bool  # record images/screenshots   (default True)
auto_paste       bool  # paste (Ctrl+V) on select    (default True)
panel_width      int   # panel default width         (default 700)
panel_height     int   # panel default height        (default 580)
theme            str   # "light" | "dark"            (default "dark")
```

Example — switch to the light theme and grow the history:

```bash
mavens-clipboard config theme light
mavens-clipboard config max_items 100
systemctl --user restart mavens-clipboard.service   # apply
```

---

## Service management

The background daemon is a **systemd user** service.

```bash
systemctl --user status  mavens-clipboard.service   # is it running?
systemctl --user restart mavens-clipboard.service    # apply code / settings changes
systemctl --user enable  mavens-clipboard.service    # start at login
systemctl --user disable mavens-clipboard.service    # don't start at login
journalctl --user -u mavens-clipboard.service -f     # live logs
```

The unit runs inside the **graphical login session** (not the background slice)
on purpose: the Screenshot portal rejects non-interactive calls from daemons
that are not in a graphical session. The service file is installed to
`~/.config/systemd/user/mavens-clipboard.service`.

### What survives a reboot

| State | Where | Restored how |
|---|---|---|
| Copied items | `~/.local/share/mavens-clipboard/history.db` | opened on daemon start |
| Settings | `~/.config/mavens-clipboard/settings.json` | read on daemon start |
| Auto-start at login | `graphical-session.target` symlink | `systemctl --user enable` (the installer does it) |
| <kbd>Super</kbd>+<kbd>V</kbd> keybinding | gsettings custom-keybinding | the installer writes it once |
| `ydotool` daemon (paste injection) | `ydotool.service` (system) | enabled by the installer |

Nothing about the *live* clipboard is persisted (that belongs to the X
selection server and dies with the display) — what you *copied* is, because
it was captured into the history while the daemon was running.

Because the service starts from `graphical-session.target`, it can beat
mutter on boot: the X display may not exist yet when the daemon's first
attempt to open it runs. The daemon therefore retries capture / publish /
focus every 5 s until they come up, so a slow XWayland never leaves it
half-disabled for the whole session.

Check after a reboot:

```bash
systemctl --user is-active mavens-clipboard.service
journalctl --user -u mavens-clipboard.service | grep -E "ready|waiting for the X display"
```

---

## Data locations

| What | Where |
|---|---|
| History (SQLite) | `~/.local/share/mavens-clipboard/history.db` |
| Settings (JSON) | `~/.config/mavens-clipboard/settings.json` |
| Python venv | `~/.local/share/mavens-clipboard/venv` |
| `clipwatch` helper binary | `~/.local/share/mavens-clipboard/clipwatch` |
| CLI wrapper | `~/.local/bin/mavens-clipboard` |
| systemd unit | `~/.config/systemd/user/mavens-clipboard.service` |

---

## Development

The package is a plain source tree — no external Python dependencies beyond
PyGObject. To run the code without the installer:

```bash
cd <repo>
python3 -m venv --system-site-packages .venv      # GTK comes from the system site
.venv/bin/pip install -e .
# build the Wayland helper if you need it:
gcc -O2 -Wall -o /tmp/mavens-clipwatch c/mavens-clipwatch.c $(pkg-config --cflags --libs wayland-client)
.venv/bin/mavens-clipboard                       # run the daemon in the foreground
```

To run an individual module for a quick smoke test (no GUI session needed for
the pure-Python parts):

```bash
python3 -c "import sys; sys.path.insert(0, 'src')"
python3 - <<'PY'
import sys; sys.path.insert(0, 'src')
from mavens_clipboard.history import HistoryStore
from datetime import datetime, timezone
db = HistoryStore('/tmp/test-history.db')
db.add_text('hello clipboard', max_items=50, max_item_bytes=4_000_000)
print(db.list()[0].preview)
PY
```

Rebuild the installed helper after editing the C source by re-running
`scripts/install.sh` (or the `gcc` line above), then restart the service.

### Tests

```bash
python3 -m pytest tests -q
```

71 tests cover the store (dedup, caps, pinning, the `html_content` migration),
focus classification, and the paste state machine (including the regressions
below). The tests marked `*_live` talk to the real X server and are skipped
automatically when there is no display; they publish into the session's real
clipboard, so run them when a momentary clipboard change is harmless.

Two regressions are pinned by tests because both were invisible in normal use:

- **Events left in Xlib's queue.** `XSync` and every other round trip pull
  waiting events off the socket into Xlib's own queue, where a GLib I/O watch
  never sees them. The compositor's first "give me your targets" arrived within
  a millisecond of publishing and then sat unserved for 0.4–1.9 s, so the
  paste landed in the app's *old* clipboard content. The owner now drains after
  every X call.
- **A trailing newline in the copied-files marker.** Nautilus takes both the
  operation and the file list from `x-special/gnome-copied-files` and rejects
  the entire clipboard if any line is empty, so pasting a file into a folder
  silently did nothing.

### Known limitations

- Apps whose paste shortcut is not `Ctrl+V` (most terminals use
  `Ctrl+Shift+V`) are not pasted into; the daemon deliberately does not
  synthesise keystrokes other than the standard paste.
- Verification is best-effort: the daemon logs whether the target app read the
  data, but does not surface it in the panel.
- If the window the user came from is an X11 client that never regains focus,
  the paste is skipped rather than sent to whatever else has focus.
- Without `XFixes` the daemon cannot tell when the compositor has announced the
  offer, so it falls back to a short settle delay.
- A `mavens-clipboard paste <id>` run from a shell owns the clipboard only for
  the lifetime of that process; the daemon's own pastes are persistent.

---

## Troubleshooting

- **Panel doesn't appear on <kbd>Super</kbd>+<kbd>V</kbd>** — confirm the
  daemon is up (`systemctl --user status mavens-clipboard.service`) and that the
  keybinding was installed (`gsettings get \
  org.gnome.settings-daemon.plugins.media-keys custom-keybindings`).
- **"background capture disabled (no X11 display)"** in the logs — the daemon
  could not open an X11/XWayland display. Make sure you logged into a GNOME
  session (not SSH-only).
- **Pasting doesn't reach the target app** — ensure the `ydotool` daemon is
  running (`sudo ydotoold`) and the service's `YDOTOOL_SOCKET` env matches
  `/run/ydotool_socket`. The daemon logs the outcome of every paste
  (`journalctl --user -u mavens-clipboard.service`): `pasted` means the app
  read the data, `unverified` means the keystroke was sent but no read was
  seen, and `aborted:*` means there was no valid target window to paste into.
- **Screenshots fail / prompt for permission** — re-grant portal permission
  (the installer does this; also done at each daemon start).

---

## License

Licensed for personal use. See the repository for terms.
