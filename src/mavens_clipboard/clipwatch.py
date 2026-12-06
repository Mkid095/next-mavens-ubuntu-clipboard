"""Daemon-side access to the Wayland clipboard via the persistent
``mavens-clipwatch`` helper process.

The helper is started ONCE at daemon startup and lives until the daemon
exits: one long-lived Wayland connection, zero per-read process
spawning. It speaks a tiny line protocol over its stdin/stdout:

    daemon -> helper   READ  <mime> <maxbytes>
                      WRITE <mime> <b64data>
                      QUIT
    helper -> daemon   READOK   <mime> <b64> [TRUNC]
                      READFAIL <mime> <reason>
                      WRITEOK | WRITEFAIL <reason>
                      OFFER <mime1>;<mime2>;...   (selection changed)
                      DEAD                            (fatal)

The helper emits ``OFFER`` lines whenever the selection changes *and the
helper currently holds keyboard focus* — which is exactly when we want
to capture. The panel re-presents after every clipboard action and also
reads the current selection on open, so no change is lost on compositors
that suppress OFFER while the panel is not focused.

If the helper dies unexpectedly the client respawns it; that is the only
process spawn in the whole app besides one-shot paste-injection commands.
"""

from __future__ import annotations

import base64
import logging
import threading
import subprocess

log = logging.getLogger(__name__)

_TEXT_MIME = "text/plain;charset=utf-8"
_IMAGE_MIME = "image/png"
_URI_MIME = "text/uri-list"


class ClipWatch:
    """Owns the helper process and a reader thread for its output."""

    def __init__(self, helper_bin: str = "mavens-clipwatch") -> None:
        self._bin = helper_bin
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._offer_queue: list[str] = []
        self._offer_ev = threading.Event()
        self._pending: dict[int, _ResponseBox] = {}
        self._reader: threading.Thread | None = None
        self._stopping = threading.Event()

    # -- lifecycle ----------------------------------------------------

    def start(self) -> None:
        if self._spawn():
            self._reader = threading.Thread(
                target=self._reader_loop, name="clipwatch-reader", daemon=True
            )
            self._reader.start()
            log.info("clipwatch helper started (pid %s)", self._proc.pid)
        else:
            log.error("mavens-clipwatch not found at %s — build it with "
                      "'make helper' or run scripts/install.sh", self._bin)

    def stop(self) -> None:
        self._stopping.set()
        with self._lock:
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.stdin.write(b"QUIT\n")
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
        with self._lock:
            self._proc = None
        if self._reader:
            self._reader.join(timeout=2)

    def _spawn(self) -> bool:
        try:
            self._proc = subprocess.Popen(
                [self._bin],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            self._proc = None
            return False
        ok = False
        for _ in range(200):
            line = self._proc.stdout.readline()
            if not line:
                break
            text = line.decode(errors="replace").strip()
            if text == "READY":
                ok = True
                break
            if text.startswith("OFFER"):
                self._enqueue_offer(text)
        if not ok:
            log.warning("clipwatch helper did not reach READY (missing "
                        "seat/data-device?) — capture will be degraded")
        with self._lock:
            self._proc = self._proc if ok else self._proc
        return ok

    # -- OFFER events --------------------------------------------------

    def wait_for_offer(self, timeout: float | None = None) -> str | None:
        """Block until one OFFER line is queued; return it (or None on timeout)."""
        deadline = None
        with self._lock:
            if self._offer_queue:
                return self._offer_queue.pop(0)
        if timeout is not None:
            if not self._offer_ev.wait(timeout):
                return None
        else:
            self._offer_ev.wait()
        with self._lock:
            return self._offer_queue.pop(0) if self._offer_queue else None

    def drain_offers(self) -> list[str]:
        with self._lock:
            offers, self._offer_queue = self._offer_queue, []
        if offers:
            self._offer_ev.clear()
        return offers

    def _enqueue_offer(self, line: str) -> None:
        with self._lock:
            self._offer_queue.append(line)
        self._offer_ev.set()

    # -- reader thread -------------------------------------------------

    def _reader_loop(self) -> None:
        while not self._stopping.is_set():
            with self._lock:
                proc = self._proc
            if proc is None or proc.poll() is not None:
                if not self._stopping.is_set():
                    log.warning("clipwatch helper died; respawning")
                    with self._lock:
                        for box in self._pending.values():
                            box.fail("dead")
                        self._pending.clear()
                    if self._spawn():
                        continue
                break
            line = proc.stdout.readline()
            if not line:
                continue
            text = line.decode(errors="replace").rstrip("\n")
            if text.startswith(("READOK", "READFAIL", "WRITEOK", "WRITEFAIL")):
                with self._lock:
                    for box in list(self._pending.values()):
                        if not box.done.is_set():
                            box.value = text
                            box.done.set()
                            del self._pending[box.id]
            elif text.startswith("OFFER"):
                self._enqueue_offer(text)
            elif text == "DEAD":
                break

    # -- command plumbing ------------------------------------------------

    def _cmd(self, command: str, response_timeout: float = 15.0) -> str:
        box = _ResponseBox()
        with self._lock:
            proc = self._proc
            if proc is None:
                box.value = "ERR dead"
            else:
                try:
                    proc.stdin.write((command + "\n").encode())
                    proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    box.value = "ERR dead"
                else:
                    self._pending[box.id] = box
        if box.value:
            return box.value
        box.done.wait(response_timeout)
        return box.value or "ERR timeout"

    # -- public API ------------------------------------------------------

    def read_text(self, max_bytes: int = 4 * 1024 * 1024) -> bytes | None:
        resp = self._cmd(f"READ {_TEXT_MIME} {max_bytes}")
        if not resp.startswith("READOK"):
            return None
        payload = resp.split(" ", 2)[2].split(" ", 1)[0]
        data = base64.b64decode(payload)
        if resp.endswith("TRUNC"):
            log.debug("text read truncated at %d bytes", max_bytes)
        return data or None

    def read_image(self, max_bytes: int = 4 * 1024 * 1024) -> bytes | None:
        resp = self._cmd(f"READ {_IMAGE_MIME} {max_bytes}")
        if not resp.startswith("READOK"):
            return None
        payload = resp.split(" ", 2)[2].split(" ", 1)[0]
        return base64.b64decode(payload) or None

    def write_text(self, text: str, mime: str = _TEXT_MIME) -> bool:
        b64 = base64.b64encode(text.encode("utf-8")).decode()
        return self._cmd(f"WRITE {mime} {b64}") == "WRITEOK"

    def write_image(self, png: bytes, mime: str = _IMAGE_MIME) -> bool:
        b64 = base64.b64encode(png).decode()
        return self._cmd(f"WRITE {mime} {b64}") == "WRITEOK"

    def write_uris(self, uris) -> bool:
        """Offer copied files/folders natively on the Wayland clipboard
        as ``text/uri-list`` — the form GTK/Qt file managers read back
        as a file list, so they paste the files, not path text."""
        uris = [str(u) for u in uris if u]
        if not uris:
            return False
        blob = ("\r\n".join(uris) + "\r\n").encode("utf-8")  # RFC 2483
        return self.write_image(blob, _URI_MIME)


class _ResponseBox:
    def __init__(self) -> None:
        self.id = id(self)
        self.done = threading.Event()
        self.value = ""

    def fail(self, reason: str) -> None:
        self.value = f"ERR {reason}"
        self.done.set()
