"""The paste pipeline's decision logic.

Every scenario drives PasteController with fake focus / clipboard /
injector objects and a manual scheduler, so the rules — "never inject
while our own UI has focus", "skip rather than guess", "confirm the
paste" — are tested without a display.
"""

import pytest

from mavens_clipboard.focus import WindowFocus
from mavens_clipboard.paste import PasteController

OURS, CLIENT, OTHER = WindowFocus.OURS, WindowFocus.CLIENT, WindowFocus.OTHER


class FakeWriter:
    def __init__(self):
        self._owns = True
        self.requests_served = 0
        self.compositor_told = True   # X11ClipboardOwner.announced()

    def owns(self):
        return self._owns

    def announced(self):
        return self.compositor_told


class FakeInjector:
    def __init__(self, enabled=True, on_press=None):
        self.enabled = enabled
        self.presses = 0
        self.on_press = on_press

    def inject_ctrl_v(self):
        self.presses += 1
        if self.on_press is not None:
            self.on_press()
        return self.enabled


class FakeFocus:
    """Replays a script of focus states, one per poll (the last repeats)."""

    def __init__(self, *script):
        self.script = list(script)
        self.reads = 0
        self.activated = []

    def classify(self):
        self.reads += 1
        return self.script[min(self.reads - 1, len(self.script) - 1)]

    def activate(self, win):
        self.activated.append(win)
        return True


class ManualScheduler:
    """Runs scheduled steps in order, advancing the clock by each delay."""

    def __init__(self):
        self.queue = []
        self.clock = 0

    def schedule(self, ms, step):
        self.queue.append((ms, step))
        return id(step)

    def cancel(self, source_id):
        self.queue = [q for q in self.queue if id(q[1]) != source_id]

    def run(self, limit=1000):
        """Faithful to GLib: a callback returning True is re-armed with the
        same interval, one returning False is gone. A step that both
        schedules a new step and returns True would fork the chain — which
        is exactly the bug this catches."""
        fired = 0
        while self.queue and fired < limit:
            ms, step = self.queue.pop(0)
            self.clock += ms
            again = step()
            if again:
                self.queue.insert(0, (ms, step))
            fired += 1
        assert fired < limit, "pipeline did not settle"

    def steps(self, count):
        """Run exactly ``count`` steps, however the pipeline feels about it."""
        for _ in range(count):
            assert self.queue, "nothing is scheduled"
            ms, step = self.queue.pop(0)
            self.clock += ms
            if step():
                self.queue.insert(0, (ms, step))


def build(*focus_script, enabled=True, app_reads=True):
    writer, injector = FakeWriter(), FakeInjector(enabled)
    if app_reads:
        # The fake target app reads the clipboard the moment Ctrl+V lands,
        # as any real app does; the pipeline verifies exactly that.
        injector.on_press = lambda: setattr(writer, "requests_served",
                                            writer.requests_served + 1)
    focus = FakeFocus(*focus_script)
    sched, done = ManualScheduler(), []
    ctrl = PasteController(writer, injector, focus, on_finish=done.append,
                           schedule=sched.schedule, cancel=sched.cancel,
                           now=lambda: sched.clock)
    return ctrl, writer, injector, focus, sched, done


# -- the happy paths -----------------------------------------------------


@pytest.mark.parametrize("state", [OTHER, CLIENT])
def test_pastes_once_focus_is_off_our_windows(state):
    """A Wayland-native target (OTHER) and an X11 target (CLIENT) both paste."""
    ctrl, writer, injector, focus, sched, done = build(state)
    ctrl.paste(lambda: True)
    assert injector.presses == 0            # never in the publish's own tick
    sched.run()
    assert injector.presses == 1
    assert ctrl.last_outcome == PasteController.PASTED
    assert done == [PasteController.PASTED]


def test_waits_for_several_stable_focus_reads_before_pressing():
    """Focus is in transit right after the panel hides: ours, ours, target."""
    ctrl, writer, injector, focus, sched, done = build(OURS, OURS, OTHER, OTHER)
    ctrl.paste(lambda: True)
    sched.run()
    assert injector.presses == 1
    assert focus.reads == 2 + PasteController.STABLE_READS


def test_unstable_focus_does_not_count_as_stable():
    """Focus flickering back onto us resets the stability count."""
    script = [OTHER, OTHER, OURS, OTHER, OTHER, OTHER]
    ctrl, writer, injector, focus, sched, done = build(*script)
    ctrl.paste(lambda: True)
    sched.run()
    assert injector.presses == 1
    assert focus.reads == len(script)


# -- never into our own UI, never on a guess -----------------------------


def test_never_injects_while_the_panel_keeps_focus():
    ctrl, writer, injector, focus, sched, done = build(OURS)
    ctrl.paste(lambda: True)
    sched.run()
    assert injector.presses == 0
    assert ctrl.last_outcome == PasteController.ABORTED_FOCUS
    # it kept checking for the whole settle window before giving up
    assert sched.clock >= PasteController.SETTLE_MAX_MS


def test_x11_target_that_does_not_get_focus_back_is_activated_then_pasted():
    ctrl, writer, injector, focus, sched, done = build(*([OTHER] * 40 + [CLIENT]))
    ctrl.paste(lambda: True, target=0x600003)
    sched.run()
    assert focus.activated == [0x600003]    # asked the WM exactly once
    assert injector.presses == 1
    assert ctrl.last_outcome == PasteController.PASTED


def test_x11_target_that_never_returns_aborts_instead_of_guessing():
    """Focus went elsewhere and the target never came back: do not paste
    into whatever happens to be focused."""
    ctrl, writer, injector, focus, sched, done = build(OTHER)
    ctrl.paste(lambda: True, target=0x600003)
    sched.run()
    assert focus.activated == [0x600003]
    assert injector.presses == 0
    assert ctrl.last_outcome == PasteController.ABORTED_TARGET


def test_lost_clipboard_means_no_injection():
    """Something else copied between publish and paste: injecting now
    would paste *its* content."""
    ctrl, writer, injector, focus, sched, done = build(OTHER)
    ctrl.paste(lambda: True)
    writer._owns = False
    sched.run()
    assert injector.presses == 0
    assert ctrl.last_outcome == PasteController.LOST_OWNERSHIP


def test_failed_publish_presses_nothing():
    ctrl, writer, injector, focus, sched, done = build(OTHER)
    assert ctrl.paste(lambda: False) is False
    sched.run()
    assert injector.presses == 0
    assert ctrl.last_outcome == PasteController.PUBLISH_FAILED


def test_publish_exception_is_contained():
    ctrl, writer, injector, focus, sched, done = build(OTHER)
    def boom():
        raise RuntimeError("clipboard exploded")
    assert ctrl.paste(boom) is False
    assert ctrl.last_outcome == PasteController.PUBLISH_FAILED
    sched.run()
    assert injector.presses == 0


# -- copy-only mode and verification -------------------------------------


def test_auto_paste_off_leaves_the_clip_on_the_clipboard():
    ctrl, writer, injector, focus, sched, done = build(OTHER, enabled=False)
    ctrl.paste(lambda: True)
    sched.run()
    assert injector.presses == 1            # injection was attempted once
    assert ctrl.last_outcome == PasteController.COPY_ONLY


def test_paste_is_verified_by_the_target_reading_the_clipboard():
    """Even an app that reads the clipboard within the injection call
    itself is seen (the baseline is taken before the keystroke)."""
    ctrl, writer, injector, focus, sched, done = build(OTHER)
    ctrl.paste(lambda: True)
    sched.run()
    assert ctrl.last_outcome == PasteController.PASTED


def test_paste_nobody_read_is_reported_not_assumed():
    ctrl, writer, injector, focus, sched, done = build(OTHER, app_reads=False)
    ctrl.paste(lambda: True)
    sched.run()
    assert injector.presses == 1
    assert ctrl.last_outcome == PasteController.UNVERIFIED


# -- sequencing ----------------------------------------------------------


def test_a_new_paste_supersedes_the_pending_one():
    ctrl, writer, injector, focus, sched, done = build(OTHER, OTHER, OTHER, OTHER)
    ctrl.paste(lambda: True)                # user picks, then immediately...
    ctrl.paste(lambda: True)                # ...picks again
    sched.run()
    # only the second paste ran, and it ran exactly once
    assert injector.presses == 1
    assert len(done) == 1
    assert done == [PasteController.PASTED]


# -- Wayland-native targets read the compositor's copy -------------------


def test_wayland_target_waits_until_the_compositor_has_the_clip():
    """Mutter only mirrors our X11 ownership into Wayland once the X server
    announces it; pasting before that pastes the PREVIOUS clipboard."""
    ctrl, writer, injector, focus, sched, done = build(OTHER)
    writer.compositor_told = False
    ctrl.paste(lambda: True)
    sched.steps(6)                        # a few polls: focus fine, clipboard not
    assert injector.presses == 0
    assert ctrl.last_outcome is None      # still waiting, nothing given up
    writer.compositor_told = True
    sched.run()
    assert injector.presses == 1
    assert ctrl.last_outcome == PasteController.PASTED


def test_wayland_target_without_the_compositor_aborts_instead_of_pasting_stale():
    ctrl, writer, injector, focus, sched, done = build(OTHER)
    writer.compositor_told = False
    ctrl.paste(lambda: True)
    sched.run()
    assert injector.presses == 0
    assert ctrl.last_outcome == PasteController.ABORTED_ANNOUNCE
    assert sched.clock >= PasteController.ANNOUNCE_MAX_MS


def test_x11_target_does_not_wait_for_the_compositor():
    """An X11 app reads our selection directly — no mirroring involved."""
    ctrl, writer, injector, focus, sched, done = build(CLIENT)
    writer.compositor_told = False
    pressed_at = []
    injector.on_press = lambda: (pressed_at.append(sched.clock),
                                 setattr(writer, "requests_served", 1))[1]
    ctrl.paste(lambda: True)
    sched.run()
    assert injector.presses == 1
    assert ctrl.last_outcome == PasteController.PASTED
    assert pressed_at < [200]            # it did not sit out the announce window


def test_a_writer_that_cannot_report_the_announcement_never_blocks():
    ctrl, writer, injector, focus, sched, done = build(OTHER)
    writer.announced = None                # e.g. a writer that cannot tell
    ctrl.paste(lambda: True)
    sched.run()
    assert ctrl.last_outcome == PasteController.PASTED

