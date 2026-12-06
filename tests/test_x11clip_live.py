"""The native X11 CLIPBOARD owner against the real X server.

These tests need a graphical session; they are skipped otherwise:

    cd next-mavens-ubuntu-clipboard && python -m pytest tests

They publish into the session's real CLIPBOARD, so run them when a
momentary clipboard change is harmless.
"""

import time

import pytest

from mavens_clipboard.x11clip import X11ClipboardOwner
from xclient import SelectionClient, pump

TEXT = "héllo ✓"
UTF8, PLAIN = "UTF8_STRING", "text/plain;charset=utf-8"
HTML = "text/html"


@pytest.fixture(scope="module")
def owner():
    owner = X11ClipboardOwner()
    if not owner.start():
        pytest.skip("no X display (run inside the graphical session)")
    yield owner
    owner.stop()


@pytest.fixture
def client():
    try:
        client = SelectionClient()
    except RuntimeError as exc:
        pytest.skip(str(exc))
    yield client
    client.close()


def publish_rich(owner):
    assert owner.publish([
        (UTF8, TEXT.encode()),
        (PLAIN, TEXT.encode()),
        ("STRING", TEXT.encode("latin-1", "replace")),
        (HTML, b"<b>h\xc3\xa9llo</b>"),
    ])


# -- single requests -----------------------------------------------------


def test_take_ownership_and_serve_each_target_byte_for_byte(owner, client):
    publish_rich(owner)
    assert owner.owns()

    assert client.convert(client.atom(UTF8)) == (client.atom(UTF8), 8, TEXT.encode())
    assert client.convert(client.atom(PLAIN)) == (client.atom(PLAIN), 8, TEXT.encode())
    assert client.convert(client.atom(HTML)) == (client.atom(HTML), 8, b"<b>h\xc3\xa9llo</b>")
    # XA_STRING is Latin-1 by definition: ✓ has no mapping there
    assert client.convert(client.atom("STRING")) == (client.atom("STRING"), 8, "héllo ?".encode("latin-1"))


def test_targets_lists_everything_offered_with_the_protocol_atoms_first(owner, client):
    publish_rich(owner)
    _type, fmt, raw = client.convert(client.atom("TARGETS"))
    atoms = [int.from_bytes(raw[i:i + 4], "little") for i in range(0, len(raw), 4)]
    assert fmt == 32 and _type == 4  # XA_ATOM
    assert atoms == [client.atom(a) for a in
                     ("TARGETS", "TIMESTAMP", "MULTIPLE", "SAVE_TARGETS",
                      UTF8, PLAIN, "STRING", HTML)]


def test_timestamp_is_the_ownership_time_not_zero(owner, client):
    publish_rich(owner)
    _type, fmt, raw = client.convert(client.atom("TIMESTAMP"))
    assert fmt == 32
    assert int.from_bytes(raw[:4], "little") > 0


def test_a_target_that_was_never_offered_is_refused(owner, client):
    publish_rich(owner)
    assert client.convert(client.atom("image/png")) is None


def test_large_payload_is_served_intact(owner, client):
    blob = bytes(range(256)) * 3000          # 768 KB, every byte value
    assert owner.publish([("application/x-mavens-test", blob)])
    assert client.convert(client.atom("application/x-mavens-test")) == (
        client.atom("application/x-mavens-test"), 8, blob)


# -- MULTIPLE -----------------------------------------------------------


def test_multiple_answers_several_targets_in_one_round_trip(owner, client):
    publish_rich(owner)
    utf8, html, png = client.atom(UTF8), client.atom(HTML), client.atom("image/png")
    answered = client.convert_multiple([utf8, html, png])
    assert answered == {
        utf8: TEXT.encode(),
        html: b"<b>h\xc3\xa9llo</b>",
        png: None,                            # not offered: struck out, the rest still served
    }


# -- ownership ----------------------------------------------------------


def test_a_new_owner_takes_over_and_the_old_one_stops_answering(owner, client):
    publish_rich(owner)
    second = X11ClipboardOwner()
    assert second.start()
    try:
        assert second.publish([(UTF8, b"second owner")])
        pump(0.2)                            # let the first owner see its SelectionClear
        assert not owner.owns()
        assert second.owns()
        assert client.convert(client.atom(UTF8))[2] == b"second owner"
    finally:
        second.stop()
    pump(0.2)
    assert not second.owns()


def test_publishing_nothing_reports_failure(owner):
    assert owner.publish([]) is False
    assert owner.publish([("UTF8_STRING", None)]) is False


# -- robustness ---------------------------------------------------------


def test_owner_survives_a_requestor_that_dies_mid_request(owner, client):
    """A requestor window can vanish before we write the answer to it.
    That is an X BadWindow error — the default handler would abort the
    process; the owner must swallow it and keep serving."""
    publish_rich(owner)
    doomed = SelectionClient()
    doomed.convert_without_waiting(doomed.atom(UTF8))
    doomed.close()                            # gone before the answer
    pump(0.3)                                 # the owner now answers a dead window
    assert owner.owns()
    assert client.convert(client.atom(UTF8))[2] == TEXT.encode()


def test_requests_served_counts_only_data_transfers(owner, client):
    """Exercised directly: other clients (the daemon's poller, Mutter's
    bridge) may legitimately read the clipboard at any moment, so a live
    before/after delta around single requests would not be meaningful."""
    publish_rich(owner)
    before = owner.requests_served
    requestor = client.win
    assert owner._answer(requestor, owner._a_targets, client.atom("_MAVENS_T1"))
    assert owner._answer(requestor, owner._a_timestamp, client.atom("_MAVENS_T2"))
    assert owner.requests_served == before          # protocol atoms are not data
    assert owner._answer(requestor, owner._a_save_targets, client.atom("_MAVENS_T3"))
    assert owner.requests_served == before
    assert owner._answer(requestor, client.atom(HTML), client.atom("_MAVENS_T4"))
    assert owner.requests_served == before + 1
    assert owner._answer(requestor, client.atom("image/png"), client.atom("_MAVENS_T5")) == 0
    assert owner.requests_served == before + 1      # a refusal is not a transfer


def test_target_names_mirror_what_is_offered(owner):
    publish_rich(owner)
    assert owner.target_names() == [
        "TARGETS", "TIMESTAMP", "MULTIPLE", "SAVE_TARGETS",
        UTF8, PLAIN, "STRING", HTML]


# -- events that arrive while we are inside an X call ---------------------


def test_a_request_arriving_during_our_own_x_call_is_served_at_once(owner, client):
    """Regression. XSync (and every round trip) pulls waiting events into
    Xlib's own queue, OFF the socket. Events left there would never wake the
    I/O watch, so the compositor's very first "give me your targets" — which
    arrives within a millisecond of publish() — sat unserved until some
    unrelated client happened to send us another event (0.4–1.9 s measured).
    The request must be answered by the time our own call returns, with no
    trip through the main loop."""
    publish_rich(owner)
    before = owner.requests_served
    doomed = SelectionClient()
    doomed.convert_without_waiting(doomed.atom(UTF8))
    time.sleep(0.02)                       # let the request reach our socket
    owner.owns()                           # a plain round trip, no main loop
    # (other clients may read the clipboard at any moment, hence ">" not "==")
    assert owner.requests_served > before, "request left sitting in Xlib's queue"
    doomed.close()


def test_ownership_is_announced_immediately_after_publish(owner):
    """The compositor can only mirror our clip once the X server announces
    the ownership; with the queue always drained that happens inside
    publish() itself."""
    publish_rich(owner)
    pump(0.01)
    assert owner.announced()

