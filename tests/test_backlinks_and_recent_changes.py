"""Direct storage-layer tests for backlinks / recent-changes / list_page_paths
(§4.1 / §4.3 of docs/POC_SPEC.md — on-the-fly, no persisted index)."""

from pathlib import Path

import pytest

from wiki_api.storage.local import LocalFileStorage


@pytest.fixture
def storage(tmp_path: Path) -> LocalFileStorage:
    return LocalFileStorage(root=tmp_path / "wiki")


def test_list_page_paths_excludes_history_dir(storage: LocalFileStorage) -> None:
    storage.write_page("a.md", "a", author="alice")
    storage.write_page("dir/b.md", "b", author="alice")
    assert set(storage.list_page_paths()) == {"a.md", "dir/b.md"}


def test_backlinks_finds_pages_linking_by_bare_target(storage: LocalFileStorage) -> None:
    storage.write_page("notes/hello.md", "hi", author="alice")
    storage.write_page("world.md", "See [[hello]] for more.", author="alice")

    assert storage.get_backlinks("notes/hello.md") == ["world.md"]


def test_backlinks_empty_when_nothing_links(storage: LocalFileStorage) -> None:
    storage.write_page("lonely.md", "no links here", author="alice")
    assert storage.get_backlinks("lonely.md") == []


def test_backlinks_works_for_not_yet_created_page(storage: LocalFileStorage) -> None:
    storage.write_page("world.md", "See [[hello]].", author="alice")
    # "hello.md" was never created -- backlinks should still find the
    # reference (it'll render as a "new page" link in the UI).
    assert storage.get_backlinks("hello.md") == ["world.md"]


def test_backlinks_excludes_self_reference(storage: LocalFileStorage) -> None:
    storage.write_page("self.md", "Links to [[self]].", author="alice")
    assert storage.get_backlinks("self.md") == []


def test_backlinks_not_yet_created_page_does_not_steal_an_ambiguous_real_match(
    storage: LocalFileStorage,
) -> None:
    """Regression test: querying backlinks for a nonexistent page must not
    change which REAL page an ambiguous [[link]] resolves to. A naive
    "inject the queried path as a candidate" implementation let a
    not-yet-created page whose path happened to sort before an existing
    ambiguous match falsely steal that match's backlink."""
    storage.write_page("a/dup.md", "x", author="alice")
    storage.write_page("b/dup.md", "x", author="alice")
    storage.write_page("other.md", "See [[dup]] for details.", author="alice")

    # The real, unambiguous resolution: [[dup]] -> min("a/dup.md", "b/dup.md") == "a/dup.md".
    assert storage.get_backlinks("a/dup.md") == ["other.md"]
    assert storage.get_backlinks("b/dup.md") == []
    # "0/dup.md" was never created; it only sorts before "a/dup.md" as a
    # string. It must NOT be credited with other.md's backlink.
    assert storage.get_backlinks("0/dup.md") == []


def test_backlinks_skips_non_utf8_md_file_without_crashing(storage: LocalFileStorage, tmp_path: Path) -> None:
    """A stray *.md file with invalid UTF-8 bytes must not break backlink
    computation for every OTHER page in the wiki (get_backlinks scans all
    pages on every call, so an uncaught decode error here has a wiki-wide
    blast radius, not just a single-page one)."""
    storage.write_page("world.md", "hello", author="alice")
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8 [[world]]")

    assert storage.get_backlinks("world.md") == []  # doesn't raise UnicodeDecodeError


def test_recent_changes_newest_first_and_limit(storage: LocalFileStorage) -> None:
    storage.write_page("a.md", "a", author="alice", message="first")
    storage.write_page("b.md", "b", author="alice", message="second")
    storage.write_page("a.md", "a2", author="alice", message="third")  # bump a.md's date

    changes = storage.get_recent_changes()
    assert changes[0].path == "a.md"
    assert changes[0].message == "third"

    limited = storage.get_recent_changes(limit=1)
    assert len(limited) == 1
    assert limited[0].path == "a.md"
