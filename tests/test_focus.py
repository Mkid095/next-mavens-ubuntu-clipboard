"""Focus classification rules (no display needed: the raw X reads are stubbed)."""

import os

import pytest

from mavens_clipboard.focus import WindowFocus

ROOT = 0x346          # what XDefaultRootWindow returned on the dev box
LEADER = 0x600003     # mutter's own leader window: "a Wayland app has focus"
PANEL = 0x4C00007     # the panel's X11 window
EDITOR = 0x3A0000B    # some X11 app
DEAD = 0x1B0000D      # a window that is gone (not in the client list)
DIALOG = 0x5E00002    # a dialog of ours the tracker was never told about

OURS, CLIENT, OTHER = WindowFocus.OURS, WindowFocus.CLIENT, WindowFocus.OTHER


def tracker(active, *, ours=(), clients=()):
    """A WindowFocus with the X reads replaced by fixed answers."""
    f = WindowFocus()
    f._dpy = 1                      # "connected"
    f._root = ROOT
    f._active = lambda: active
    f._is_ours = lambda win: win in set(ours)
    f._client_list = lambda: list(clients)
    return f


def no_display_reports_other_and_refuses_to_activate():
    f = WindowFocus()               # never started
    assert f.available is False
    assert f.classify() == OTHER
    assert f.active_window() == 0
    assert f.remember_target() == 0
    assert f.activate(EDITOR) is False


@pytest.mark.parametrize("win, expected", [
    (0, OTHER),          # nothing focused
    (ROOT, OTHER),       # the root window itself
    (LEADER, OTHER),     # a Wayland-native app has focus: invisible to X
    (DEAD, OTHER),       # unmanaged: not an app the user can paste into
])
def test_only_managed_x11_clients_count_as_targets(win, expected):
    assert tracker(win, clients=[PANEL, EDITOR]).classify(win) == expected


def test_an_x11_app_window_is_the_client_target():
    assert tracker(EDITOR, ours=(PANEL,), clients=[PANEL, EDITOR]).classify() == CLIENT


def test_the_panel_window_is_recognised_as_ours():
    assert tracker(PANEL, ours=(PANEL,), clients=[PANEL, EDITOR]).classify() == OURS


def test_ours_wins_over_the_client_list():
    """The panel *is* a managed X11 client; ownership must be judged first."""
    assert tracker(PANEL, ours=(PANEL,), clients=[PANEL, EDITOR]).classify() == OURS


def test_is_ours_covers_registered_windows_and_any_window_of_this_process():
    """A dialog the tracker was never told about still blocks the paste,
    because its _NET_WM_PID is ours. (The pid read itself is stubbed.)"""
    f = WindowFocus()
    f._panel_wins = {PANEL}
    pids = {EDITOR: 999, DIALOG: os.getpid()}
    f._pid_of = lambda win: pids.get(win, 0)
    assert f._is_ours(PANEL)
    assert f._is_ours(DIALOG)
    assert not f._is_ours(EDITOR)


def test_stale_active_window_is_read_fresh_every_time():
    active = [EDITOR]
    f = tracker(0, ours=(PANEL,), clients=[PANEL, EDITOR])
    f._active = lambda: active[0]
    assert f.classify() == CLIENT
    active[0] = PANEL
    assert f.classify() == OURS


# -- remembering where the user came from ---------------------------------


def test_remember_target_records_the_x11_app_that_had_focus():
    f = tracker(EDITOR, ours=(PANEL,), clients=[PANEL, EDITOR])
    assert f.remember_target() == EDITOR
    assert f.target() == EDITOR


def test_remember_target_is_unknown_for_a_wayland_native_app():
    f = tracker(LEADER, clients=[PANEL, EDITOR])
    assert f.remember_target() == 0


def test_remember_target_keeps_the_real_target_when_our_own_window_has_focus():
    """The Preferences dialog just closed and the panel re-presents: that is
    not a target change."""
    f = tracker(EDITOR, ours=(PANEL,), clients=[PANEL, EDITOR])
    f.remember_target()
    f._active = lambda: PANEL
    assert f.remember_target() == EDITOR
    f._active = lambda: LEADER                      # user really moved on
    assert f.remember_target() == 0


def test_add_panel_window_is_registered():
    f = WindowFocus()
    f.add_panel_window(PANEL)
    f.add_panel_window(None)        # ignored, never raises
    f.add_panel_window(0)
    assert f._panel_wins == {PANEL}
