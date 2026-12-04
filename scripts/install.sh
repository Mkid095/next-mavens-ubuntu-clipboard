#!/usr/bin/env bash
# Mavens Clipboard installer.
#
# 1. builds the C clipwatch helper and installs it
# 2. installs the Python package into a dedicated venv
# 3. installs a systemd user service
# 4. binds Super+V to the panel (GNOME) — freeing the notification list
#
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="$HOME/.local/bin"
VENV="$HOME/.local/share/mavens-clipboard/venv"
HELPER_DIR="$HOME/.local/share/mavens-clipboard"
PYTHON=/usr/bin/python3
APP_ID="dev.mavens.Clipboard"
say()  { printf '\033[1;32m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*"; }

[ -x "$PYTHON" ] || { warn "$PYTHON not found — install python3 first"; exit 1; }

# --- 1. build the persistent clipboard helper -------------------------
# kill any stray helper from earlier test runs (never fatal)
pkill -f "mavens-clipwatch" 2>/dev/null || true
pkill -f "share/mavens-clipboard/clipwatch" 2>/dev/null || true
sleep 0.3

say "Building the clipwatch helper"
mkdir -p "$HELPER_DIR"
gcc -O2 -Wall -Wno-unused-parameter -Wno-unused-function -o "$HELPER_DIR/clipwatch" \
    "$REPO_DIR/c/mavens-clipwatch.c" \
    $(pkg-config --cflags --libs wayland-client)
say "helper built at $HELPER_DIR/clipwatch"

# --- 2. Python package into a venv ------------------------------------
say "Installing mavens-clipboard into $VENV"
"$PYTHON" -m venv --clear --system-site-packages "$VENV"
"$VENV/bin/pip" install -q -e "$REPO_DIR"
mkdir -p "$BIN_DIR"
# wrapper: export the ydotool socket so auto-paste reaches the root daemon
cat > "$BIN_DIR/mavens-clipboard" <<'WRAPPER'
#!/bin/sh
export YDOTOOL_SOCKET=/run/ydotool_socket
exec "$HOME/.local/share/mavens-clipboard/venv/bin/mavens-clipboard" "$@"
WRAPPER
chmod +x "$BIN_DIR/mavens-clipboard"

# --- 3. systemd user service ------------------------------------------
say "Installing the systemd user service"
install -Dm644 "$REPO_DIR/data/mavens-clipboard.service" \
    "$HOME/.config/systemd/user/mavens-clipboard.service"
# point ExecStart at the wrapper (which sets YDOTOOL_SOCKET)
sed -i "s|^ExecStart=.*|ExecStart=$BIN_DIR/mavens-clipboard|" \
    "$HOME/.config/systemd/user/mavens-clipboard.service"
sed -i "s|^PYTHONPATH=.*|PYTHONPATH=$VENV/lib/python3.14/site-packages|" \
    "$HOME/.config/systemd/user/mavens-clipboard.service" 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable --now mavens-clipboard.service 2>/dev/null || \
    warn "could not start the service now (no GUI session?) — it will start at login"

# --- 3b. screenshot-portal permission (non-interactive captures) -------
# The xdg-desktop-portal Screenshot portal only honours non-interactive
# calls from apps whose app id has the "screenshot" permission; the
# daemon has no .desktop entry, so the portal may see it as app id "".
# Grant both — the daemon also re-grants on every startup.
if command -v busctl >/dev/null; then
    say "Granting non-interactive Screenshot-portal permission"
    for appid in "" "$APP_ID"; do
        busctl --user call \
            org.freedesktop.impl.portal.PermissionStore \
            /org/freedesktop/impl/portal/PermissionStore \
            org.freedesktop.impl.portal.PermissionStore SetPermission \
            'sbssas' screenshot true "$appid" screenshot \
            'as' 2 allow persistent >/dev/null 2>&1 \
            || warn "could not grant screenshot permission for app id '$appid'"
    done
fi

# --- 4. Super+V keybinding (GNOME) -------------------------------------
if command -v gsettings >/dev/null; then
    say "Binding Super+V to the Mavens Clipboard panel (GNOME)"
    # free up Super+V (the notification list) if it is in use
    if gsettings list-schemas 2>/dev/null | grep -qx org.gnome.shell.keybindings; then
        gsettings set org.gnome.shell.keybindings toggle-message-tray "[]" || true
    fi
    PATH_KEY="/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mavens/"
    BASE="org.gnome.settings-daemon.plugins.media-keys"
    CURRENT=$(gsettings get "$BASE" custom-keybindings)
    if [[ "$CURRENT" != *"$PATH_KEY"* ]]; then
        if [[ "$CURRENT" == "@as []" || "$CURRENT" == "[]" ]]; then
            NEW="['$PATH_KEY']"
        else
            NEW="${CURRENT%]*}, '$PATH_KEY']"
        fi
        gsettings set "$BASE" custom-keybindings "$NEW"
    fi
    SCHEMA="$BASE.custom-keybinding:$PATH_KEY"
    gsettings set "$SCHEMA" name 'Mavens Clipboard'
    gsettings set "$SCHEMA" command "$BIN_DIR/mavens-clipboard toggle"
    gsettings set "$SCHEMA" binding '<Super>v'
    say "Super+V is now Mavens Clipboard"
fi

say "Done! Copy something, then press Super+V."
