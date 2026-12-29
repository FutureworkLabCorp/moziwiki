"""Direct storage-layer tests for backlinks / recent-changes / list_page_paths
(§4.1 / §4.3 of docs/SPEC.md — on-the-fly, no persisted index)."""

from pathlib import Path

import pytest

from moziwiki.storage.base import GraphEdge
from moziwiki.storage.local import LocalFileStorage


@pytest.fixture
def storage(tmp_path: Path) -> LocalFileStorage:
    return LocalFileStorage(root=tmp_path / "wiki")


def test_list_page_paths_excludes_history_dir(storage: LocalFileStorage) -> None:
    storage.write_page("a.md", "a", author="alice")
    storage.write_page("dir/b.md", "b", author="alice")
    assert set(storage.list_page_paths()) == {"a.md", "dir/b.md"}


def test_list_page_paths_is_alphabetically_sorted_by_string_not_by_path_object(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a round-4 audit finding: list_page_paths() used
    to `sorted()` the raw pathlib Path objects before converting them to
    relative-path strings. Path comparison orders by path-*segment* tuples,
    not by the final joined string, so a file whose name is a string-prefix
    of a sibling directory's name (here: "foo.md" vs. the directory "foo/")
    came out in the OPPOSITE order from what a caller sorting on the
    returned strings would expect ("." sorts before "/" in ASCII, so
    "foo.md" < "foo/bar.md" as strings, but as Path objects the directory's
    contents sort first)."""
    storage.write_page("foo.md", "x", author="alice")
    storage.write_page("foo/bar.md", "y", author="alice")

    assert storage.list_page_paths() == ["foo.md", "foo/bar.md"]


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


def test_backlinks_ambiguous_match_resolves_correctly_across_a_unicode_composition_mismatch(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed MEDIUM round-43 audit finding:
    get_backlinks()'s `index_paths = confirmed_paths if rel_path not in
    all_paths else [*confirmed_paths, rel_path]` used plain Python string
    membership (`rel_path not in all_paths`) instead of the NFC-normalized
    comparison this exact method already uses for every OTHER
    composition-sensitive check (the self-skip check right before the
    scan loop; the final `resolved == rel_path` match at the bottom of
    the method). On a filesystem/authoring workflow where the on-disk
    page name and the client-supplied `path` this request resolves from
    carry different (but visually identical) Unicode compositions -- an
    NFD-composed filename (written directly to disk here, simulating a
    filesystem/sync tool that normalizes writes this way -- see
    storage/local.py's own module docstring on why this is treated as an
    ordinary scenario, not a contrived one) queried via an NFC-typed path
    (the ordinary, common case for this exact deployment's own Korean/
    Hangul content) -- the plain-string check wrongly concluded `rel_path`
    was "not in the snapshot" even though it's genuinely the SAME page,
    reproducing the exact `min(candidates)` ambiguity-tie-break bug this
    test's own sibling above (`..._does_not_steal_an_ambiguous_real_match`)
    already guards against for a DIFFERENT trigger (a not-yet-created
    page) -- here, `rel_path` IS the alphabetically-first, real, winning
    side of a same-basename collision, and wrongly omitting it from
    `index_paths` flipped the ambiguous [[link]] onto the OTHER, losing
    page instead."""
    import unicodedata

    nfc_name = unicodedata.normalize("NFC", "café")  # single precomposed "é"
    nfd_name = unicodedata.normalize("NFD", "café")  # "e" + combining acute
    assert nfc_name != nfd_name  # sanity: these really are different byte sequences

    # "aaa/<page>.md" written directly to disk with an NFD-composed name --
    # the alphabetically-first (i.e. correctly WINNING) side of the
    # ambiguous collision below.
    (storage.root / "aaa").mkdir(parents=True)
    (storage.root / "aaa" / f"{nfd_name}.md").write_text("target page a")
    # "bbb/<page>.md" -- the real, colliding second page, written through
    # the ordinary API (NFC, the typical composition a real client sends).
    storage.write_page(f"bbb/{nfc_name}.md", f"See [[{nfc_name}]]", author="alice")

    # Queried via the NFC-composed path -- the ordinary, common form a
    # real client/URL would use -- even though the real file on disk is
    # NFD-composed.
    assert storage.get_backlinks(f"aaa/{nfc_name}.md") == [f"bbb/{nfc_name}.md"]
    assert storage.get_backlinks(f"bbb/{nfc_name}.md") == []


def test_backlinks_still_credited_when_an_ambiguous_competitor_is_deleted_before_its_own_scan_turn(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed major round-22 audit finding:
    get_backlinks() built its `all_paths_index` once, up front, from an
    unlocked list_page_paths() snapshot, BEFORE the per-page scan loop
    even started -- then resolved each freshly-read page's links against
    that same, never-revalidated index. If a page participating in
    resolve_target_path()'s ambiguity tie-break (min(candidates)) is
    deleted by a concurrent delete_page() after the snapshot but before
    the scan reaches its own turn, the stale index kept "resolving"
    against a page that's already gone by the time any page's content is
    actually read -- producing a result that matched neither the state at
    call-start nor at any instant during the scan. Mirrors get_link_graph()'s
    identical round-20 fix and its own test of the same shape."""
    storage.write_page("aaa.md", "first page, no links", author="alice")
    storage.write_page("notes/target.md", "target page", author="alice")
    storage.write_page("archive/target.md", "archive target page", author="alice")
    storage.write_page("source.md", "a link: [[target]]", author="alice")

    # Sanity: while archive/target.md still exists, [[target]] resolves
    # to it (the alphabetically-first ambiguous match), not to
    # notes/target.md.
    #
    # NEITHER page sits at the vault root, deliberately: since intermediate
    # path suffixes became resolvable, an EXACT full-path match wins over a
    # merely-ambiguous one (see resolve_target_path), so a root-level
    # `target.md` would no longer be decided by the `min()` tie-break this
    # test needs as its vehicle. The concurrency behaviour under test is
    # unchanged -- only the setup needed to still produce a genuine tie.
    assert storage.get_backlinks("notes/target.md") == []

    real_lock_for = LocalFileStorage._lock_for

    def lock_for_then_race_a_delete(self, rel_path):
        if rel_path == "aaa.md":
            # Runs the real delete_page(), through the real per-page lock,
            # to completion -- BEFORE archive/target.md's own turn in the
            # scan loop (it sorts after "aaa.md" alphabetically), the
            # exact interleaving this fix closes.
            self.delete_page("archive/target.md", author="bob")
        return real_lock_for(self, rel_path)

    monkeypatch.setattr(LocalFileStorage, "_lock_for", lock_for_then_race_a_delete)

    result_during_race = storage.get_backlinks("notes/target.md")

    assert result_during_race == ["source.md"]
    assert not storage.page_exists("archive/target.md")


def test_backlinks_skips_non_utf8_md_file_without_crashing(storage: LocalFileStorage, tmp_path: Path) -> None:
    """A stray *.md file with invalid UTF-8 bytes must not break backlink
    computation for every OTHER page in the wiki (get_backlinks scans all
    pages on every call, so an uncaught decode error here has a wiki-wide
    blast radius, not just a single-page one)."""
    storage.write_page("world.md", "hello", author="alice")
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8 [[world]]")

    assert storage.get_backlinks("world.md") == []  # doesn't raise UnicodeDecodeError


def test_backlinks_does_not_misattribute_a_link_to_the_wrong_same_basename_page(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-30 audit finding: an
    existing-but-unreadable page (a non-UTF-8 *.md file -- this module's
    own docstring treats "friendly to being opened directly in an editor,
    synced via Dropbox/JuiceFS" as a first-class, real scenario) used to
    be dropped ENTIRELY from get_backlinks()'s own resolution index (a
    bare `continue`, unlike get_link_graph()'s round-20 fix, which keeps
    such a page as a valid resolution TARGET while just skipping it as a
    link SOURCE). When two pages share a basename and the alphabetically-
    first one (the one an ambiguous [[link]] should correctly resolve to)
    is the unreadable one, the link was silently misattributed to the
    OTHER, readable page instead -- get_link_graph() correctly resolved
    the edge to the real winning page, while get_backlinks() on the wrong
    (readable) page incorrectly reported the same link as its own."""
    storage.write_page("bbb/keep.md", "readable page", author="alice")
    (storage.root / "aaa").mkdir(parents=True, exist_ok=True)
    (storage.root / "aaa" / "keep.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8")
    storage.write_page("linker.md", "See [[keep]] for details.", author="alice")

    # aaa/keep.md sorts first alphabetically -- the correct resolution
    # target for the ambiguous [[keep]] link, confirmed independently via
    # get_link_graph() (already correctly hardened, round 20).
    assert storage.get_link_graph().edges == [GraphEdge(source="linker.md", target="aaa/keep.md")]

    # get_backlinks() must agree: the link belongs ONLY to aaa/keep.md,
    # not also (incorrectly) to bbb/keep.md.
    assert storage.get_backlinks("aaa/keep.md") == ["linker.md"]
    assert storage.get_backlinks("bbb/keep.md") == []


def test_backlinks_matches_across_unicode_normalization_forms(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed round-10 audit finding:
    get_backlinks() compared the resolved link target against the queried
    rel_path with plain `==`, without the NFC normalization
    markup.resolve_target_path() already applies internally for its own
    matching -- so a real backlink was silently dropped whenever the
    queried page path's Unicode composition differed from how the target
    page's filename is actually composed on disk (e.g. an NFD-composed
    filename, as older macOS/HFS+ tooling can produce, queried via the
    ordinary NFC form a browser/JS client would send)."""
    import unicodedata

    nfd_name = unicodedata.normalize("NFD", "café.md")
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / nfd_name).write_text("cafe content\n")
    storage.write_page("note.md", "See [[café]] for details.", author="alice")

    nfc_query = unicodedata.normalize("NFC", "café.md")
    assert storage.get_backlinks(nfc_query) == ["note.md"]


def test_recent_changes_newest_first_and_limit(storage: LocalFileStorage) -> None:
    # Page names are deliberately chosen so alphabetical order and
    # modification order DISAGREE ("z.md" is written last/most recently but
    # sorts last alphabetically too -- if this test instead wrote "a.md"
    # then "b.md" then re-bumped "a.md", as it used to, it couldn't tell a
    # real date sort apart from a broken one that silently fell back to
    # list_pages()'s alphabetical order: "a.md" would land first either
    # way. Found auditing this -- verified directly: swapping
    # get_recent_changes()'s body for `return self.list_pages()[:limit]`
    # (no date sort at all) still passed the old version of this test).
    storage.write_page("z.md", "z", author="alice", message="first")
    storage.write_page("a.md", "a", author="alice", message="second")
    storage.write_page("z.md", "z2", author="alice", message="third")  # bump z.md's date -> newest

    changes = storage.get_recent_changes()
    assert [c.path for c in changes] == ["z.md", "a.md"]
    assert changes[0].message == "third"

    limited = storage.get_recent_changes(limit=1)
    assert len(limited) == 1
    assert limited[0].path == "z.md"


# -- regression tests for round-26 audit findings -------------------------


def test_backlinks_ignores_wikilink_shaped_text_sitting_in_frontmatter(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed major round-26 audit finding:
    get_backlinks() (via markup.extract_wikilinks()) used to scan a page's
    FULL raw content including its YAML frontmatter -- a frontmatter
    property value containing literal `[[Target]]`-shaped text (a real,
    common Obsidian-vault authoring pattern, e.g. a `related:` property)
    was counted as a genuine backlink even though the actually-rendered
    page (which splits frontmatter off before rendering) contains no such
    link anywhere -- a confusing "Backlinks" entry with nothing to click
    through to on the linking page itself."""
    storage.write_page("target.md", "Just a target page, nothing special.\n", author="alice")
    storage.write_page(
        "source.md",
        '---\nrelated: "[[target]]"\n---\nThis page body has no real wikilink to target at all.\n',
        author="alice",
    )

    assert storage.get_backlinks("target.md") == []


def test_link_graph_ignores_wikilink_shaped_text_sitting_in_frontmatter(storage: LocalFileStorage) -> None:
    """Regression guard for the fix above, at get_link_graph()'s own
    independent extract_wikilinks() call site (backing GET /graph and the
    graph-page UI): the same frontmatter-property text must not produce a
    phantom graph edge either."""
    storage.write_page("target.md", "Just a target page, nothing special.\n", author="alice")
    storage.write_page(
        "source.md",
        '---\nrelated: "[[target]]"\n---\nThis page body has no real wikilink to target at all.\n',
        author="alice",
    )

    graph = storage.get_link_graph()
    assert graph.edges == []


# -- regression tests for round-27 audit findings -------------------------


def test_backlinks_ignores_a_wikilink_hidden_inside_a_comment(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed major round-27 audit finding: the
    identical bug class as the round-26 frontmatter fix above, one level
    down -- a [[Target]] hidden inside an Obsidian %%comment%% (rendered
    as nothing at all, docs/SPEC.md Section 5.3.2) was still counted as a
    real backlink by get_backlinks(), which never stripped %%...%% spans
    before scanning."""
    storage.write_page("target.md", "Just a target page, nothing special.\n", author="alice")
    storage.write_page("source.md", "This page body. %%[[target]]%% Nothing visible links to target.\n", author="alice")

    assert storage.get_backlinks("target.md") == []


def test_link_graph_ignores_a_wikilink_hidden_inside_a_comment(storage: LocalFileStorage) -> None:
    """Regression guard for the fix above, at get_link_graph()'s own
    independent extract_wikilinks() call site."""
    storage.write_page("target.md", "Just a target page, nothing special.\n", author="alice")
    storage.write_page("source.md", "This page body. %%[[target]]%% Nothing visible links to target.\n", author="alice")

    graph = storage.get_link_graph()
    assert graph.edges == []
