"""Screenshot capture via the xdg-desktop-portal Screenshot portal.

Runs entirely on the compositor (mutter grabs the frame with its own
GPU/DMABUF and writes a PNG) and a plain Python D-Bus client hands the
result over — so it is independent of this app's own graphics path and
never spawns a capture process of its own.

A non-interactive portal call is only honoured when the caller app has
the ``screenshot`` permission in the xdg-desktop-portal PermissionStore
(``SetPermission screenshot <appid> screenshot [allow persistent]``).
On first run, install.sh grants that permission for our app id, so the
capture below returns immediately and silently.

The result is a ``file://`` URI under the user's Pictures dir; we read
it and return the PNG bytes.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from typing import Optional

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

log = logging.getLogger(__name__)

PORTAL = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
IFACE = "org.freedesktop.portal.Screenshot"
PERM_SERVICE = "org.freedesktop.impl.portal.PermissionStore"
PERM_PATH = "/org/freedesktop/impl/portal/PermissionStore"
PERM_IFACE = "org.freedesktop.impl.portal.PermissionStore"

REQUEST_TIMEOUT_MS = 30000


class Screenshot:
    def __init__(self, app_id: str = "dev.mavens.Clipboard") -> None:
        self._app_id = app_id

    # -- D-Bus helpers --------------------------------------------------

    @staticmethod
    def _bus() -> Optional[Gio.DBusConnection]:
        try:
            return Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception:  # noqa: BLE001
            log.debug("no session bus", exc_info=True)
            return None

    def grant_permission(self) -> bool:
        """Best-effort: mark the screenshot permission as allow+persistent.

        The portal resolves the caller's app id from its .desktop file; a
        daemon started by systemd has no .desktop entry, so the portal
        sees it as a plain host app with app id ``""``. Grant for both
        that and our own app id so non-interactive captures never prompt.
        """
        bus = self._bus()
        if bus is None:
            return False
        ok = True
        for app_id in ("", self._app_id):
            try:
                bus.call_sync(
                    PERM_SERVICE, PERM_PATH, PERM_IFACE, "SetPermission",
                    GLib.Variant("(sbssas)",
                                 ("screenshot", True, app_id, "screenshot",
                                  ["allow", "persistent"])),
                    None, Gio.DBusCallFlags.NONE, 5000, None)
            except Exception as exc:  # noqa: BLE001
                log.debug("could not set screenshot permission for %r (%s)",
                          app_id, exc)
                ok = False
        if ok:
            log.info("screenshot portal permission granted for %s",
                     self._app_id)
        return ok

    # -- capture --------------------------------------------------------

    def capture(self) -> Optional[bytes]:
        """Grab the screen now and return PNG bytes, or None on failure."""
        bus = self._bus()
        if bus is None:
            return None
        # No handle_token: the portal generates one. interactive=False means
        # it only returns immediately when the app has the screenshot
        # permission (granted by install.sh and on daemon startup).
        params = GLib.Variant(
            "(sa{sv})",
            ("/",
             {"interactive": GLib.Variant("b", False),
              "modal": GLib.Variant("b", False)}))
        try:
            r = bus.call_sync(PORTAL, PATH, IFACE, "Screenshot",
                              params, GLib.VariantType("(o)"),
                              Gio.DBusCallFlags.NONE, REQUEST_TIMEOUT_MS, None)
            request_path = r.unpack()[0]
        except GLib.Error as exc:
            log.warning("screenshot portal call failed: %s", exc.message)
            return None

        got: dict = {"done": threading.Event(), "uri": None}

        # GDBusSignalFunc callback: (conn, sender, path, iface, member,
        # params, user_data). We only need the params (a (us) Response).
        def _on_dbus_signal(conn, sender, path, iface, member, params, _u):
            self._on_response(params, got)

        sub = bus.signal_subscribe(
            None, "org.freedesktop.portal.Request", "Response",
            request_path, None, Gio.DBusSignalFlags.NONE,
            _on_dbus_signal, None)

        def wait_loop() -> None:
            ctx = GLib.MainContext.default()
            import time as _t
            deadline = _t.monotonic() + REQUEST_TIMEOUT_MS / 1000
            while _t.monotonic() < deadline and not got["done"].is_set():
                if ctx.iteration(False):
                    continue
                _t.sleep(0.02)

        try:
            wait_loop()
        finally:
            bus.signal_unsubscribe(sub)

        uri = got["uri"]
        if not uri:
            log.warning("screenshot request produced no URI "
                        "(portal dialog may have appeared)")
            return None
        return self._read_uri(uri)

    @staticmethod
    def _on_response(params: GLib.Variant, box: dict) -> None:
        code, results = params.unpack()
        if code == 0 and results:
            uri = results.get("uri") if hasattr(results, "get") else None
            box["uri"] = str(uri)
        box["done"].set()

    @staticmethod
    def _read_uri(uri: str) -> Optional[bytes]:
        m = re.fullmatch(r"file://(.*)", uri)
        if not m:
            return None
        path = os.path.expanduser(m.group(1))
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except OSError as exc:
            log.warning("could not read screenshot %s: %s", path, exc)
            return None
