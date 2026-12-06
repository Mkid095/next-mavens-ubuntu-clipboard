"""History store: copied files, rich text, schema migration."""

import sqlite3

import pytest

from mavens_clipboard.history import ContentKind, HistoryStore

URIS = ["file:///tmp/a%20b.txt", "file:///home/me/Documents"]


@pytest.fixture
def store(tmp_path):
    s = HistoryStore(tmp_path / "history.db")
    yield s
    s.close()


# -- copied files / folders ---------------------------------------------


def test_copied_files_are_stored_as_uris_not_text(store):
    item = store.add_uris(URIS, 50, 1 << 20)

    assert item.kind is ContentKind.URI
    assert item.uris == tuple(URIS)              # verbatim, never flattened
    assert item.image_png is None
    assert store.get(item.id).uris == tuple(URIS)


def test_uri_preview_shows_readable_names(store):
    item = store.add_uris(URIS, 50, 1 << 20)
    assert item.preview == "a b.txt  (+1 more)"

    one = store.add_uris(["file:///srv/data/report.pdf"], 50, 1 << 20)
    assert one.preview == "report.pdf"

    web = store.add_uris(["https://example.dev/x"], 50, 1 << 20)
    assert web.preview == "https://example.dev/x"   # other schemes stay as written


def test_recopying_the_same_files_bumps_instead_of_duplicating(store):
    first = store.add_uris(URIS, 50, 1 << 20)
    other = store.add_uris(["file:///etc/hostname"], 50, 1 << 20)
    again = store.add_uris(list(reversed(URIS[:1])) + URIS[1:], 50, 1 << 20)

    assert again.id == first.id
    assert len(store.list()) == 2
    assert [i.id for i in store.list()] == [first.id, other.id]  # most recent first


def test_uris_are_deduped_and_empties_dropped(store):
    item = store.add_uris(["", "  ", "file:///a", "file:///a", None], 50, 1 << 20)
    assert item.uris == ("file:///a",)
    assert store.add_uris([], 50, 1 << 20) is None
    assert store.add_uris(["", " "], 50, 1 << 20) is None


def test_oversized_uri_list_is_refused(store):
    assert store.add_uris(["file:///" + "x" * 5000], 50, 1024) is None


# -- rich text -----------------------------------------------------------


def test_rich_text_keeps_its_html_and_is_distinct_from_plain(store):
    plain = store.add_text("Bold words", 50, 1 << 20)
    rich = store.add_text("Bold words", 50, 1 << 20, html="<b>Bold</b> words")

    assert plain.html is None
    assert rich.html == "<b>Bold</b> words"
    assert rich.id != plain.id            # they paste differently
    assert len(store.list()) == 2


def test_plain_text_identity_is_unchanged_for_existing_rows(store):
    """Rows written before rich text existed must still match a re-copy."""
    before = store.add_text("hello", 50, 1 << 20)
    again = store.add_text("hello", 50, 1 << 20, html=None)
    blank = store.add_text("hello", 50, 1 << 20, html="   ")   # whitespace = no html
    assert again.id == before.id
    assert blank.id == before.id
    assert blank.html is None


def test_html_counts_toward_the_size_cap(store):
    assert store.add_text("ok", 50, 40, html="x" * 40) is None


# -- schema --------------------------------------------------------------


def _legacy_db(path):
    db = sqlite3.connect(path)
    db.execute(
        """CREATE TABLE clips (
               id TEXT PRIMARY KEY, kind TEXT NOT NULL, text_content TEXT,
               image_content BLOB, content_hash TEXT NOT NULL,
               pinned INTEGER NOT NULL DEFAULT 0,
               created_at TEXT NOT NULL, last_used_at TEXT NOT NULL)"""
    )
    db.execute(
        "INSERT INTO clips VALUES ('abc','text','old value',NULL,'h',1,"
        "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
    )
    db.commit()
    db.close()


def test_database_from_before_rich_text_is_migrated_in_place(tmp_path):
    path = tmp_path / "old.db"
    _legacy_db(path)

    store = HistoryStore(path)
    try:
        cols = {r[1] for r in store._db.execute("PRAGMA table_info(clips)")}
        assert "html_content" in cols

        items = store.list()
        assert len(items) == 1
        assert items[0].text == "old value"
        assert items[0].html is None
        assert items[0].pinned is True

        # and new rich rows can be written alongside
        assert store.add_text("new", 50, 1 << 20, html="<i>new</i>") is not None
        assert len(store.list()) == 2
    finally:
        store.close()


def test_unknown_kind_degrades_to_text_instead_of_breaking_the_list(store):
    store.add_text("keep me", 50, 1 << 20)
    store._db.execute(
        "INSERT INTO clips (id, kind, text_content, content_hash, created_at,"
        " last_used_at) VALUES ('zzz','hologram','from the future','f',"
        "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')"
    )
    store._db.commit()

    items = {i.id: i for i in store.list()}
    assert set(items) == {"zzz", next(k for k in items if k != "zzz")}
    assert items["zzz"].kind is ContentKind.TEXT
    assert items["zzz"].text == "from the future"
