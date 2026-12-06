"""SQLite-backed clipboard history with Windows-style semantics.

- re-copying existing content moves it to the top (no duplicates)
- cap: `max_items` unpinned entries, `max_item_bytes` per item
- pinned entries never evicted
- images stored inline as PNG blobs
- copied files/folders stored as their native ``text/uri-list`` URIs
  (``ContentKind.URI``, one URI per line in ``text``) — never flattened
  to path text, so pasting into a file manager pastes the files
- rich text kept alongside plain text in ``html`` when the source
  offered ``text/html`` (formatting survives the round trip)
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from urllib.parse import unquote, urlparse


class ContentKind(str, Enum):
    TEXT = "text"
    IMAGE = "image"
    URI = "uri"  # copied files/folders (text/uri-list)


@dataclass(frozen=True)
class ClipItem:
    id: str
    kind: ContentKind
    text: str | None
    image_png: bytes | None
    content_hash: str
    pinned: bool
    created_at: datetime
    last_used_at: datetime
    html: str | None = None  # rich-text flavour of a TEXT item, if any

    @property
    def uris(self) -> tuple[str, ...]:
        """URI-list entries (files/folders), one per line in ``text``."""
        if self.kind is ContentKind.URI and self.text:
            return tuple(u for u in self.text.split("\n") if u)
        return ()

    @property
    def preview(self) -> str:
        if self.kind is ContentKind.IMAGE:
            return "[image]"
        if self.kind is ContentKind.URI:
            return _uri_preview(self.uris)
        first = (self.text or "").splitlines()[0] if self.text else ""
        return first[:120]


def _uri_label(uri: str) -> str:
    """file:///home/me/a%20b.txt -> 'a b.txt'; other schemes stay as-is."""
    try:
        parsed = urlparse(uri)
    except ValueError:
        return uri
    if parsed.scheme == "file":
        path = unquote(parsed.path).rstrip("/")
        return path.rsplit("/", 1)[-1] or path
    return uri


def _uri_preview(uris) -> str:
    names = [_uri_label(u) for u in uris]
    if not names:
        return "[files]"
    more = f"  (+{len(names) - 1} more)" if len(names) > 1 else ""
    return names[0] + more


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_to_local(dt: datetime) -> datetime:
    return dt.astimezone()


class HistoryStore:
    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(self._path), check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            """
            CREATE TABLE IF NOT EXISTS clips (
                id             TEXT PRIMARY KEY,
                kind           TEXT NOT NULL,
                text_content   TEXT,
                image_content  BLOB,
                content_hash   TEXT NOT NULL,
                pinned         INTEGER NOT NULL DEFAULT 0,
                created_at     TEXT NOT NULL,
                last_used_at   TEXT NOT NULL
            )
            """
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_clips_hash ON clips(content_hash)"
        )
        self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_clips_used ON clips(last_used_at)"
        )
        # Rich-text column added after the first release: migrate in place.
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(clips)")}
        if "html_content" not in cols:
            self._db.execute("ALTER TABLE clips ADD COLUMN html_content TEXT")
        self._db.commit()

    # -- capture --------------------------------------------------------

    def add_text(self, text: str, max_items: int, max_item_bytes: int,
                 html: str | None = None) -> ClipItem | None:
        if not text.strip():
            return None
        html = html if html and html.strip() else None
        size = len(text.encode("utf-8")) + len((html or "").encode("utf-8"))
        if size > max_item_bytes:
            return None
        return self._store(ContentKind.TEXT, text, None,
                           _content_hash(text, "text", html),
                           max_items, pinned_now=False, html=html)

    def add_image(self, png: bytes, max_items: int, max_item_bytes: int) -> ClipItem | None:
        if not png:
            return None
        if len(png) > max_item_bytes:
            return None
        return self._store(ContentKind.IMAGE, None, png, _content_hash(png, "image"),
                          max_items, pinned_now=False)

    def add_uris(self, uris, max_items: int, max_item_bytes: int) -> ClipItem | None:
        """Store copied files/folders exactly as the clipboard offered
        them (text/uri-list). The URIs are the item: they are what gets
        published again on paste, so a file manager receives files, not
        a path string."""
        clean = list(dict.fromkeys(u.strip() for u in uris if u and u.strip()))
        if not clean:
            return None
        blob = "\n".join(clean)
        if len(blob.encode("utf-8")) > max_item_bytes:
            return None
        return self._store(ContentKind.URI, blob, None, _content_hash(blob, "uri"),
                          max_items, pinned_now=False)

    def _store(self, kind, text, image_png, content_hash, max_items, pinned_now,
               html=None) -> ClipItem:
        with self._lock:
            row = self._db.execute(
                "SELECT id FROM clips WHERE content_hash = ? AND kind = ?",
                (content_hash, kind.value),
            ).fetchone()
            now = _now().isoformat()
            if row:
                # re-copy: bump to top, do not duplicate
                self._db.execute(
                    "UPDATE clips SET last_used_at = ? WHERE id = ?", (now, row[0])
                )
                self._db.commit()
                item = self.get(row[0])
                assert item is not None
                return item
            clip_id = _new_id()
            self._db.execute(
                "INSERT INTO clips (id, kind, text_content, image_content,"
                " content_hash, pinned, created_at, last_used_at, html_content)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (clip_id, kind.value, text, image_png, content_hash, 0, now, now,
                 html),
            )
            self._evict(max_items)
            self._db.commit()
            return self.get(clip_id)

    def _evict(self, max_items: int) -> None:
        rows = self._db.execute(
            "SELECT id FROM clips WHERE pinned = 0 ORDER BY last_used_at DESC"
        ).fetchall()
        excess = len(rows) - max_items
        if excess <= 0:
            return
        for (cid,) in rows[max_items:]:
            self._db.execute("DELETE FROM clips WHERE id = ?", (cid,))

    # -- read -----------------------------------------------------------

    _SELECT = ("SELECT id, kind, text_content, image_content, content_hash,"
               " pinned, created_at, last_used_at, html_content FROM clips")

    def list(self) -> list[ClipItem]:
        with self._lock:
            rows = self._db.execute(
                self._SELECT + " ORDER BY last_used_at DESC, created_at DESC"
            ).fetchall()
        return [self._row(r) for r in rows]

    def get(self, clip_id: str) -> ClipItem | None:
        with self._lock:
            row = self._db.execute(self._SELECT + " WHERE id = ?",
                                   (clip_id,)).fetchone()
        return self._row(row) if row else None

    def _row(self, r) -> ClipItem:
        try:
            kind = ContentKind(r[1])
        except ValueError:
            # A kind this build does not know (e.g. after a downgrade):
            # show it as text rather than breaking the whole list.
            kind = ContentKind.TEXT
        return ClipItem(
            id=r[0],
            kind=kind,
            text=r[2],
            image_png=r[3],
            content_hash=r[4],
            pinned=bool(r[5]),
            created_at=_parse_ts(r[6]),
            last_used_at=_parse_ts(r[7]),
            html=r[8],
        )

    # -- actions ---------------------------------------------------------

    def touch(self, clip_id: str) -> None:
        with self._lock:
            self._db.execute(
                "UPDATE clips SET last_used_at = ? WHERE id = ?",
                (_now().isoformat(), clip_id),
            )
            self._db.commit()

    def toggle_pin(self, clip_id: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT pinned FROM clips WHERE id = ?", (clip_id,)
            ).fetchone()
            if not row:
                return False
            self._db.execute(
                "UPDATE clips SET pinned = ? WHERE id = ?",
                (0 if row[0] else 1, clip_id),
            )
            self._db.commit()
            return True

    def get_pin_state(self, clip_id: str) -> bool | None:
        """Current pinned flag, or None if the item no longer exists."""
        with self._lock:
            row = self._db.execute(
                "SELECT pinned FROM clips WHERE id = ?", (clip_id,)
            ).fetchone()
        return bool(row[0]) if row else None

    def delete(self, clip_id: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM clips WHERE id = ?", (clip_id,))
            self._db.commit()

    def clear_unpinned(self) -> int:
        with self._lock:
            cur = self._db.execute("DELETE FROM clips WHERE pinned = 0")
            self._db.commit()
            return cur.rowcount

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- import ----------------------------------------------------------

    def import_row(self, clip_id, kind, text, image_png, content_hash,
                   pinned, created_at, last_used_at) -> None:
        """Insert one raw row (used to import from a WinClip database)."""
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO clips (id, kind, text_content,"
                " image_content, content_hash, pinned, created_at,"
                " last_used_at) VALUES (?,?,?,?,?,?,?,?)",
                (clip_id, kind, text, image_png, content_hash,
                 1 if pinned else 0, created_at, last_used_at),
            )
            self._db.commit()


def _new_id() -> str:
    return os.urandom(12).hex()


def _content_hash(data, kind: str, extra: str | None = None) -> str:
    """Content identity. ``extra`` (the HTML flavour of a text clip) is
    part of it, so a rich copy and a plain copy of the same words are two
    entries — they paste differently."""
    h = hashlib.sha256()
    h.update(kind.encode())
    # text and URI lists are str; image blobs are bytes
    h.update(data.encode("utf-8") if isinstance(data, str) else data)
    if kind == "text" and extra:
        h.update(b"\x00html\x00")
        h.update(extra.encode("utf-8"))
    return h.hexdigest()


def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _utc_to_local2(dt: datetime) -> datetime:
    return dt.astimezone()
