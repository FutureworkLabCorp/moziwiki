"""Direct (non-HTTP) tests for LocalFileStorage.

httpx/Starlette normalize ".." out of request URLs before routing in most
cases (see test_pages.py's traversal test), so the only way to actually
prove `_normalize_rel_path` itself rejects a raw ".." segment is to call
the storage layer directly, bypassing the HTTP client entirely.
"""

import errno
import logging
import os
import re
import shutil
import stat
import threading
import time
import unicodedata
from pathlib import Path

import pytest
from simple_rcs.simple_rcs import SimpleRCS

from moziwiki import markup, render
from moziwiki.storage import local as local_storage
from moziwiki.storage.base import PageContent, PageInfo, WikiStorage
from moziwiki.storage.exceptions import (
    CompositionTwinError,
    DestinationExistsError,
    InvalidPagePathError,
    LiveFileChangedError,
    PageConflictError,
    PageEncodingError,
    PageNotFoundError,
    PreconditionRequiredError,
    StorageAccessError,
    StorageCorruptionError,
    StorageMisconfiguredError,
    UnstorableTextError,
    VersionNotFoundError,
    WikiStorageError,
)
from moziwiki.storage.local import (
    _ASCII_WITH_A_NON_ASCII_TWIN,
    _MAX_ORPHAN_EMBED_EXPANSIONS,
    _MAX_ORPHAN_RENDER_BYTES,
    LocalFileStorage,
)


@pytest.fixture
def storage(tmp_path: Path) -> LocalFileStorage:
    return LocalFileStorage(root=tmp_path / "wiki")


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "notes/../../../etc/passwd.md",
        "../escape.md",
        "notes/.hidden.md",
        ".srcs/collide.md",
        "notes/readme.txt",
        "notes/evil\x00.md",  # embedded NUL: pathlib.resolve() raises a bare ValueError otherwise
        "notes/weird\ntitle.md",  # embedded LF: SimpleRCS treats any '\n'-containing string as
        # raw content rather than a path (see SimpleRCS.__init__), silently skipping history creation
        "a" * 500 + ".md",  # over the 400-char *whole-path* limit (see test_segment_length_limit_is_
        # actually_reached below for why this alone doesn't exercise the 200-byte *segment* limit)
    ],
)
def test_rejects_invalid_paths(storage: LocalFileStorage, bad_path: str) -> None:
    with pytest.raises(InvalidPagePathError):
        storage.page_exists(bad_path)


def test_segment_length_limit_is_actually_reached(storage: LocalFileStorage) -> None:
    """Regression test for the confirmed GPC-188 round-4 audit finding: the
    per-segment 200-byte guard (_MAX_SEGMENT_BYTES in local.py) had zero
    real coverage. The parametrized "a" * 500 + ".md" case above (and
    test_pages.py's HTTP-level equivalent) is a *single* 503-char segment,
    which trips the earlier, unconditional 400-byte *whole-path* check
    (_MAX_PATH_BYTES, renamed from _MAX_PATH_CHARS in round 42 -- see that
    constant's own docstring) first -- _normalize_rel_path never reaches
    the segment-length check at all for that input. This uses a
    multi-segment path that stays under the 400-byte whole-path limit
    while one segment alone is still past 200 bytes, so it actually
    exercises (and pins the error message of) the segment check."""
    long_segment = "b" * 250 + ".md"
    path = f"notes/{long_segment}"
    assert len(path.encode("utf-8")) < 400  # whole-path check must NOT be what trips this
    assert len(long_segment.encode("utf-8")) > 200  # the segment check must be what trips this

    with pytest.raises(InvalidPagePathError, match="segment exceeds"):
        storage.page_exists(path)


def test_whole_path_length_limit_is_measured_in_utf8_bytes_not_characters(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed MEDIUM round-42 audit finding:
    _MAX_PATH_BYTES (renamed from _MAX_PATH_CHARS) used to be checked via
    a bare `len(path)`, which counts Unicode CODE POINTS, not the UTF-8
    BYTES its own comment already justified the cap in terms of (POSIX
    NAME_MAX/macOS PATH_MAX are both byte limits) -- the same class of bug
    rounds 26/31/32 already fixed for content/message/author. A path built
    of many small Korean path segments, each individually well under the
    200-byte per-segment cap, could still total well past 400 real UTF-8
    bytes while its CHARACTER count stayed under 400 -- sailing through
    the old check untouched, right up until a real OS-level ENAMETOOLONG
    this check exists specifically to turn into a clean 400 instead."""
    # 139 repetitions of a single-character, 3-byte-in-UTF-8 Korean
    # segment ("길"), slash-separated: 282 characters total (under the
    # OLD, buggy 400-CHARACTER limit) but 560 UTF-8 bytes (over the FIXED
    # 400-BYTE limit) -- see the two asserts below, which pin exactly this
    # distinction rather than trusting the arithmetic in this comment.
    # Built as many small segments, not one long one, specifically so the
    # PER-SEGMENT 200-byte check (_MAX_SEGMENT_BYTES, already correctly
    # byte-based even before this fix) can never be what trips this --
    # isolating the whole-path check this test is actually for.
    segment = "길"
    path = "/".join([segment] * 139) + "/x.md"
    assert len(path) < 400  # the OLD (buggy) char-based check would have accepted this
    assert len(path.encode("utf-8")) > 400  # the FIXED byte-based check must reject it

    with pytest.raises(InvalidPagePathError, match="longer than 400 bytes"):
        storage.page_exists(path)


def test_write_creates_md_file_and_srcs_history_side_by_side(storage: LocalFileStorage, tmp_path: Path) -> None:
    storage.write_page("notes/hello.md", "hi\n", author="alice", message="first")

    assert (tmp_path / "wiki" / "notes" / "hello.md").read_text() == "hi\n"
    assert (tmp_path / "wiki" / ".srcs" / "notes" / "hello.md.srcs").exists()


def test_read_after_write_round_trips(storage: LocalFileStorage) -> None:
    written = storage.write_page("hello.md", "content\n", author="alice")
    read = storage.read_page("hello.md")
    assert read.content == written.content == "content\n"
    assert read.version == "1.0"


def test_read_page_of_non_utf8_file_raises_page_encoding_error(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed round-4 audit finding: read_page()
    didn't catch UnicodeDecodeError, unlike get_backlinks()/get_link_graph()
    in this same file (both already have their own non-UTF-8 regression
    tests -- test_backlinks_skips_non_utf8_md_file_without_crashing et al.).
    A page whose .md file isn't valid UTF-8 (a real scenario, not just a
    hypothetical -- see this module's own docstring on being "friendly to
    being opened directly in an editor, synced via Dropbox/JuiceFS")
    used to crash read_page() -- and every route built on it -- with an
    unhandled UnicodeDecodeError/500 instead of a clean, mapped error."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8")

    with pytest.raises(PageEncodingError):
        storage.read_page("bad.md")


def test_read_missing_page_raises(storage: LocalFileStorage) -> None:
    with pytest.raises(PageNotFoundError):
        storage.read_page("missing.md")


def test_delete_leaves_tombstone_in_history(storage: LocalFileStorage) -> None:
    storage.write_page("hello.md", "v1\n", author="alice")
    storage.delete_page("hello.md", author="bob")

    with pytest.raises(PageNotFoundError):
        storage.read_page("hello.md")

    history = storage.get_history("hello.md")
    assert history[0].message == "[deleted]"
    assert history[0].author == "bob"


def test_delete_page_placed_directly_on_disk_still_gets_a_tombstone(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed round-9 audit finding: a page whose
    .md file was placed directly under WIKI_ROOT -- never went through
    write_page, e.g. synced in via Dropbox/JuiceFS, a workflow this
    class's own module docstring explicitly supports -- has no .srcs
    history at all. Deleting it used to leave NO history trail whatsoever
    (delete_page only committed a tombstone `if history_path.exists()`),
    contradicting delete_page's own documented "nothing is silently
    destroyed" guarantee. Now seeds one real version with the page's
    current content before the tombstone, so get_history() shows both the
    captured content and the deletion, same as any other page."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "note.md").write_text("directly placed content\n")
    assert storage.page_exists("note.md")

    storage.delete_page("note.md", author="alice")

    history = storage.get_history("note.md")
    assert len(history) == 2
    assert history[0].message == "[deleted]"
    assert history[0].author == "alice"
    oldest = storage.get_version("note.md", history[-1].version)
    assert oldest.content == "directly placed content\n"


def test_delete_page_placed_directly_on_disk_with_non_utf8_content_still_deletes(
    storage: LocalFileStorage,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression guard for the fix above: content that can't be captured
    as a text version (non-UTF-8 bytes) must not block the deletion
    outright -- it falls back to a tombstone-only history.

    This docstring used to call that "still strictly better than no history
    trail at all", which measures the decision against the wrong
    alternative: the bytes on disk are perfectly intact and perfectly
    recoverable right up until this call removes them, so what is actually
    traded away is the content, not a trail. The decision stands -- there is
    no way to commit non-UTF-8 bytes as a text version, and `reconcile()`
    (which destroys nothing) reports such a page as `skipped` instead -- but
    round 51 made it an announced one: see the warning asserted below, which
    is the administrator's only notice that a CP949/EUC-KR note in a Korean
    vault is about to stop existing."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8")

    with caplog.at_level(logging.WARNING, logger="moziwiki.storage.local"):
        storage.delete_page("bad.md", author="alice")

    assert not storage.page_exists("bad.md")
    history = storage.get_history("bad.md")
    assert len(history) == 1
    assert history[0].message == "[deleted]"
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, warnings
    assert "delete_page" in warnings[0]
    assert "'bad.md'" in warnings[0]
    assert "not valid UTF-8" in warnings[0]


def test_write_page_over_a_non_utf8_live_file_warns_before_it_overwrites_the_bytes(
    storage: LocalFileStorage,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The `write_page()` half of the branch above, which had no coverage at
    all -- round 51. A PUT over a page whose live bytes are not UTF-8 is the
    obvious human reaction to `GET /pages/{path}` answering 422 for it, and
    it used to overwrite those bytes with the call reporting success, no
    history entry for them, and not one log record at any level."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "notes.md").write_bytes("옵시디언에서 CP949로 저장된 회의록\n".encode("cp949"))

    with caplog.at_level(logging.DEBUG, logger="moziwiki.storage.local"):
        storage.write_page("notes.md", "brand new content\n", author="bob", message="edit")

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, warnings
    assert "write_page" in warnings[0]
    assert "'notes.md'" in warnings[0]
    assert "not valid UTF-8" in warnings[0]


def test_reconcile_does_not_warn_about_a_non_utf8_page_it_leaves_alone(
    storage: LocalFileStorage,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The warning above says the bytes "are about to be overwritten or
    removed". `reconcile()` reaches the same branch and removes nothing --
    it reports the page as `skipped` -- so that sentence would be false for
    it, and a sweep over a vault with one such page must not cry wolf on
    every run."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "notes.md").write_bytes(b"\xff\xfe not utf-8")

    with caplog.at_level(logging.DEBUG, logger="moziwiki.storage.local"):
        report = storage.reconcile()

    assert report.skipped == ["notes.md"]
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == []


def test_if_match_conflict_reports_current_version(storage: LocalFileStorage) -> None:
    storage.write_page("hello.md", "v1\n", author="alice")
    with pytest.raises(PageConflictError) as exc_info:
        storage.write_page("hello.md", "v2\n", author="alice", if_match="0.9")
    assert exc_info.value.current_version == "1.0"


def test_get_version_unknown_raises(storage: LocalFileStorage) -> None:
    storage.write_page("hello.md", "v1\n", author="alice")
    with pytest.raises(VersionNotFoundError):
        storage.get_version("hello.md", "9.9")


def test_get_version_of_never_created_page_raises_not_found(storage: LocalFileStorage) -> None:
    """Regression test for a round-4 audit finding: get_version()'s
    `if not history_path.exists(): raise PageNotFoundError` branch (for a
    page that was never created at all, as opposed to an unknown *version*
    of a real page -- test_get_version_unknown_raises above) had zero test
    coverage at either the storage or HTTP layer."""
    with pytest.raises(PageNotFoundError):
        storage.get_version("never-created.md", "1.0")


def test_diff_versions_of_never_created_page_raises_not_found(storage: LocalFileStorage) -> None:
    """Same gap as test_get_version_of_never_created_page_raises_not_found,
    for diff_versions()'s equivalent branch."""
    with pytest.raises(PageNotFoundError):
        storage.diff_versions("never-created.md", "1.0", "1.1")


def test_diff_versions_hunk_header_has_a_newline_before_the_first_body_line(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-34 audit finding: the
    pinned simple_rcs dependency's SimpleRCS.diff() calls
    difflib.unified_diff(..., lineterm=""), which does not append a
    trailing newline to the "@@ -N,M +N,M @@" hunk-header line -- so the
    raw output used to glue the header directly onto its own first body
    line with zero separating newline, e.g. "@@ -1,3 +1,3 @@-# Hello"
    instead of "@@ -1,3 +1,3 @@\\n-# Hello". _fix_missing_hunk_header_newline()
    normalizes this at the storage layer, fixing both the HTML diff view
    and the raw JSON diff API in one place."""
    storage.write_page("hello.md", "# Hello\n\nSome body.\n", author="alice")
    storage.write_page("hello.md", "# Hello v2\n\nUpdated body.\n", author="alice")

    diff = storage.diff_versions("hello.md", "1.0", "1.1").diff
    assert "@@ -1,3 +1,3 @@\n" in diff
    assert "@@ -1,3 +1,3 @@-" not in diff
    assert "-# Hello" in diff.splitlines()


def test_diff_versions_single_line_hunk_header_also_has_a_newline(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the 1-line-hunk form
    ("@@ -N +N @@", no comma-separated line count) must be fixed
    identically to the multi-line form."""
    storage.write_page("abc.md", "abc\n", author="alice")
    storage.write_page("abc.md", "abcd\n", author="alice")

    diff = storage.diff_versions("abc.md", "1.0", "1.1").diff
    assert "@@ -1 +1 @@\n" in diff
    assert "-abc" in diff.splitlines()


def test_diff_versions_of_a_multi_hunk_diff_gets_a_newline_after_every_hunk_header(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the bug reproduces on EVERY
    hunk of a multi-hunk diff, not just the first -- the fix must apply
    to each one independently."""
    original = "\n".join(f"line{i}" for i in range(1, 17)) + "\n"
    changed = original.replace("line3", "line3-changed").replace("line13", "line13-changed")
    storage.write_page("multi.md", original, author="alice")
    storage.write_page("multi.md", changed, author="alice")

    diff = storage.diff_versions("multi.md", "1.0", "1.1").diff
    hunk_headers = [line for line in diff.splitlines() if line.startswith("@@")]
    assert len(hunk_headers) == 2
    for header in hunk_headers:
        assert diff.count(header + "\n") >= 1  # each header is its own, complete line


def test_diff_versions_content_line_shaped_like_a_hunk_header_is_not_corrupted(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed MEDIUM round-35 audit finding:
    round 34's _HUNK_HEADER_WITHOUT_NEWLINE_RE had no line-start anchor,
    so it also matched the identical "@@ -N,M +N,M @@" text shape
    wherever it happened to appear in the MIDDLE of an ordinary added/
    removed/context line -- entirely plausible for a wiki page whose own
    content discusses SimpleRCS/diff syntax. That injected a SPURIOUS
    newline mid-line, splitting one real diff line into two and
    reintroducing the exact "which lines belong together" corruption
    round 34's own fix was written to eliminate, just for legitimate
    content instead of a genuine hunk header."""
    storage.write_page("t2.md", "a\nRefer to @@ -5,2 +5,2 @@ syntax\nb\n", author="x")
    storage.write_page("t2.md", "a\nb\n", author="x")

    history = storage.get_history("t2.md")
    versions = [e.version for e in history]
    diff = storage.diff_versions("t2.md", versions[1], versions[0]).diff

    # The whole removed line must survive as ONE line, not be split into
    # two by a spurious mid-line newline.
    assert "-Refer to @@ -5,2 +5,2 @@ syntax" in diff.splitlines()
    # And the diff's own real hunk header must still get its newline fix.
    assert "@@ -1,3 +1,2 @@\n" in diff


def test_list_pages_excludes_history_dir(storage: LocalFileStorage) -> None:
    storage.write_page("a.md", "a", author="alice")
    storage.write_page("dir/b.md", "b", author="alice")

    paths = {p.path for p in storage.list_pages()}
    assert paths == {"a.md", "dir/b.md"}


# -- regression tests for the GPC-188 review findings ------------------------


def test_if_none_match_star_allows_recreate_after_soft_delete(storage: LocalFileStorage) -> None:
    """The create-only precondition must key off the live page, not history
    presence -- delete_page()'s tombstone commit must not make a since-
    deleted page look 'still existing' to a later If-None-Match: * write."""
    storage.write_page("hello.md", "v1\n", author="alice")
    storage.delete_page("hello.md", author="alice")

    written = storage.write_page("hello.md", "reborn\n", author="bob", if_none_match="*")
    assert written.content == "reborn\n"


def test_if_match_accepts_quoted_etag(storage: LocalFileStorage) -> None:
    storage.write_page("hello.md", "v1\n", author="alice")
    written = storage.write_page("hello.md", "v2\n", author="alice", if_match='"1.0"')
    assert written.version == "1.1"


def test_if_match_rejects_a_weak_etag_even_when_its_unwrapped_value_matches(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed minor round-27 audit finding:
    _if_match_satisfied() used to reuse _unquote_etag() (which strips the
    RFC 7232 `W/` weak-validator prefix, correct for If-None-Match's own
    WEAK comparison) for its own comparison too -- but RFC 7232 SS3.1
    mandates If-Match use the STRONG comparison function (SS2.3.2), under
    which a weak-tagged value must NEVER satisfy the precondition,
    regardless of whether its unwrapped value equals the current version.
    This app only emits strong ETags itself, but nothing stops a client
    from sending `If-Match: W/"<version>"`."""
    storage.write_page("hello.md", "v1\n", author="alice")  # version 1.0

    with pytest.raises(PageConflictError) as exc_info:
        storage.write_page("hello.md", "v2\n", author="alice", if_match='W/"1.0"')

    # Untouched -- the weak If-Match must not have let the write through.
    assert storage.read_page("hello.md").content == "v1\n"
    # The reported expected_version must preserve the W/ marker (round
    # 35) -- this assertion was missing here, which is exactly why the
    # round-35 regression went unnoticed by this test for two rounds.
    assert exc_info.value.expected_version == 'W/"1.0"'


def test_if_match_weak_etag_in_a_comma_separated_list_is_excluded_not_just_the_bare_case(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: a weak-tagged candidate must be
    excluded from EVERY entry of a comma-separated If-Match list, not just
    a single bare value -- a real strong match elsewhere in the SAME list
    must still succeed."""
    storage.write_page("hello.md", "v1\n", author="alice")  # version 1.0
    written = storage.write_page("hello.md", "v2\n", author="alice", if_match='W/"1.0", "1.0"')
    assert written.version == "1.1"


def test_if_none_match_weak_etag_comparison_is_unaffected_by_the_if_match_fix(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: If-None-Match must KEEP using
    weak comparison (RFC 7232 SS3.2, the opposite requirement from
    If-Match) -- a weak-tagged If-None-Match candidate whose unwrapped
    value matches the current version must still correctly fail the
    precondition (i.e. still correctly reject a create-only PUT), exactly
    as before this fix."""
    storage.write_page("hello.md", "v1\n", author="alice")  # version 1.0

    with pytest.raises(PageConflictError):
        storage.write_page("hello.md", "v2\n", author="alice", if_none_match='W/"1.0"')


def test_if_match_wildcard_succeeds_against_an_existing_page(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed round-8 audit finding: `If-Match: *`
    used to be compared as one literal string against the real version
    (`_unquote_etag(if_match) != current_version`), so it was rejected
    with a 409/412 -- but RFC 7232 §3.1 defines `*` as matching "if the
    resource currently has any representation" at all, which an existing
    page always does. Distinct from If-None-Match's own `*` handling
    (create-only, unrelated semantics)."""
    storage.write_page("hello.md", "v1\n", author="alice")
    written = storage.write_page("hello.md", "v2\n", author="alice", if_match="*")
    assert written.version == "1.1"


def test_if_match_wildcard_fails_against_a_never_created_page(storage: LocalFileStorage) -> None:
    # The RFC 7232 "any representation" condition genuinely isn't met
    # here -- there's no representation at all -- so this must still 409,
    # unlike the existing-page case above.
    with pytest.raises(PageConflictError):
        storage.write_page("never-created.md", "v1\n", author="alice", if_match="*")


def test_if_match_wildcard_fails_against_a_soft_deleted_page(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed round-10 audit finding: `If-Match: *`
    incorrectly SUCCEEDED against a soft-deleted page (no live .md file),
    silently recreating/overwriting it -- because current_version was
    derived purely from SimpleRCS history HEAD, which delete_page()'s
    tombstone commit keeps non-None even after the live file is gone. The
    sibling If-None-Match:* check (three lines away in write_page) already
    keyed off page_path.exists() instead of history presence for exactly
    this reason -- see test_if_none_match_star_allows_recreate_after_soft_delete
    below -- but the If-Match branch was never given the same treatment
    until this fix. RFC 7232 §3.1's "*" means "the resource currently has
    ANY representation", which a soft-deleted page does not."""
    storage.write_page("hello.md", "v1\n", author="alice")
    storage.delete_page("hello.md", author="alice")

    with pytest.raises(PageConflictError):
        storage.write_page("hello.md", "resurrected!\n", author="alice", if_match="*")


def test_if_match_comma_separated_list_matches_if_any_entry_matches(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed round-8 audit finding: RFC 7232
    §3.1's If-Match grammar is `"*" / 1#entity-tag` -- a comma-separated
    list of one or more entity tags, not just a single value. A real
    client sends this shape after racing concurrent edits and being
    willing to overwrite any of several versions it's seen."""
    storage.write_page("hello.md", "v1\n", author="alice")  # version 1.0
    written = storage.write_page("hello.md", "v2\n", author="alice", if_match='"0.9", "1.0", "9.9"')
    assert written.version == "1.1"


def test_if_match_comma_separated_list_fails_if_none_match(storage: LocalFileStorage) -> None:
    storage.write_page("hello.md", "v1\n", author="alice")  # version 1.0
    with pytest.raises(PageConflictError):
        storage.write_page("hello.md", "v2\n", author="alice", if_match='"0.8", "0.9"')


def test_rejected_write_to_never_created_page_leaves_no_history_file(storage: LocalFileStorage) -> None:
    """A stale/wrong If-Match against a page that was never created must be
    rejected without any filesystem side effect -- SimpleRCS's own
    constructor creates the .srcs file as a side effect of merely opening
    it, so checking the precondition *after* unconditionally constructing
    one (the original bug here) left a permanent empty history file behind
    on every rejected write. That file then made get_history() treat a
    genuinely never-created page as having history (200 [] instead of
    404) -- see the paired test below."""
    with pytest.raises(PageConflictError) as exc_info:
        storage.write_page("never-created.md", "v1\n", author="alice", if_match="1.0")
    assert exc_info.value.current_version is None

    history_path = storage.root / storage.history_dirname / "never-created.md.srcs"
    assert not history_path.exists()


def test_rejected_write_to_never_created_page_keeps_get_history_404(storage: LocalFileStorage) -> None:
    with pytest.raises(PageConflictError):
        storage.write_page("never-created.md", "v1\n", author="alice", if_match="1.0")

    with pytest.raises(PageNotFoundError):
        storage.get_history("never-created.md")


def test_page_path_directory_collision_raises_invalid_path_not_oserror(storage: LocalFileStorage) -> None:
    """'foo.md' as a file, then as a directory prefix for another page, must
    surface as InvalidPagePathError (400 at the API layer), not an unhandled
    OSError from Path.mkdir().

    Which code path answers has changed, and the docstring said the old one
    until round 47. This used to reach write_page's SECOND `except OSError`
    branch (page_path.parent.mkdir(), AFTER a real history commit for
    'foo.md/bar.md' had already gone in -- '.srcs/foo.md/bar.md.srcs'
    collides with nothing). Round 33 added `_check_no_directory_collision()`,
    which rejects the path before SimpleRCS is ever opened: no OSError
    handler runs and, crucially, nothing is committed -- the phantom-commit
    half is pinned separately by
    test_write_page_directory_collision_forward_does_not_phantom_commit_history.
    Neither `except OSError` branch is covered here, or (since round 40's
    reserved-`.srcs`-segment check) by the sibling test below."""
    storage.write_page("foo.md", "x", author="alice")
    with pytest.raises(InvalidPagePathError):
        storage.write_page("foo.md/bar.md", "y", author="alice")


def test_write_page_history_file_collision_raises_invalid_path_not_oserror(
    storage: LocalFileStorage,
) -> None:
    """A page path with a `.srcs`-suffixed directory segment is refused
    structurally, before anything touches the filesystem.

    Written for a round-4 audit finding about write_page's FIRST `except
    OSError` branch -- creating/opening the `.srcs` history file itself --
    via a filesystem collision: writing 'foo.md' creates a history file at
    '.srcs/foo.md.srcs', so 'foo.md.srcs/bar.md' would need
    '.srcs/foo.md.srcs/' to be a *directory*, colliding with that file.
    Round 40 closed the same hole one layer earlier and unconditionally:
    `_check_no_history_directory_collision()` rejects ANY segment ending in
    '.srcs' without consulting the disk, because the squatting write is the
    dangerous one and it lands before the page it blocks exists. So that is
    what this pins now, and the OSError branch has no coverage here -- the
    'foo.md' setup write this test used to open with contributed nothing
    (byte-identical error without it) and was dropped (round 47)."""
    with pytest.raises(InvalidPagePathError):
        storage.write_page("foo.md.srcs/bar.md", "y", author="alice")


def test_concurrent_read_is_serialized_against_in_flight_write(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Proves the per-page lock now covers reads, not just writes: a reader
    that arrives while a write is in its critical section must block until
    the write finishes, rather than observing a torn intermediate state.

    Regression test for the confirmed GPC-188 review finding that read_page
    et al. never took the lock write_page/delete_page use.
    """
    storage.write_page("hello.md", "v1\n", author="alice")

    write_reached_critical_section = threading.Event()
    release_write = threading.Event()
    original_atomic_write = LocalFileStorage._atomic_write  # unbound: staticmethod already unwraps to a plain function

    def slow_atomic_write(path, content, rel_path, **kwargs):
        # `**kwargs` so this stand-in keeps accepting whatever keyword-only
        # arguments the real `_atomic_write` grows -- `witness` since round
        # 51 -- and forwards them, instead of turning a signature change
        # into a TypeError inside the thread this test is timing.
        write_reached_critical_section.set()
        assert release_write.wait(timeout=5), "test deadlocked waiting to release the writer"
        original_atomic_write(path, content, rel_path, **kwargs)

    monkeypatch.setattr(LocalFileStorage, "_atomic_write", staticmethod(slow_atomic_write))

    read_results = []

    def do_write() -> None:
        storage.write_page("hello.md", "v2\n", author="bob")

    def do_read() -> None:
        assert write_reached_critical_section.wait(timeout=5), "writer never reached its critical section"
        read_results.append(storage.read_page("hello.md"))

    writer = threading.Thread(target=do_write)
    reader = threading.Thread(target=do_read)
    writer.start()
    reader.start()

    assert write_reached_critical_section.wait(timeout=5)
    # The writer is now paused mid-critical-section, holding the per-page
    # lock. If read_page() also takes that lock (the fix), the reader thread
    # must still be blocked here, however long we give it.
    reader.join(timeout=0.3)
    assert read_results == [], "reader ran while the writer held the lock -- lock no longer covers reads"

    release_write.set()
    writer.join(timeout=5)
    reader.join(timeout=5)

    assert read_results[0].content == "v2\n"
    assert read_results[0].version == "1.1"


def test_lock_table_does_not_grow_unboundedly_for_nonexistent_pages(storage: LocalFileStorage) -> None:
    """Regression test for a round-5 audit finding: _lock_for() used to
    unconditionally insert a new threading.Lock into a plain dict
    (self._locks) for every distinct path string ever requested, including
    ones that turned out not to exist -- so the table's size was driven by
    "how many distinct paths have ever been looked up", not "how many real
    pages exist". Verified directly before the fix: 500 read_page() calls
    against 500 distinct nonexistent paths grew a plain dict to 500
    entries nothing would ever remove. self._locks is now a
    weakref.WeakValueDictionary, so a lock with no active `with` block
    holding it is reclaimed automatically."""
    for i in range(500):
        with pytest.raises(PageNotFoundError):
            storage.read_page(f"nonexistent-{i}.md")

    assert len(storage._locks) == 0


def test_lock_table_keeps_a_lock_alive_while_its_with_block_is_open(storage: LocalFileStorage) -> None:
    """Companion to the test above: the weakref-based table must not evict
    a lock a thread is actively inside a `with self._lock_for(path):` block
    for -- only unused locks should be reclaimed, not in-use ones."""
    storage.write_page("hello.md", "v1\n", author="alice")
    with storage._lock_for("hello.md"):
        assert len(storage._locks) == 1
    assert len(storage._locks) == 0


# -- regression tests for round-6 audit findings ------------------------


def test_root_that_is_a_regular_file_raises_storage_misconfigured_not_silently_empty(
    tmp_path: Path,
) -> None:
    """Before this fix, list_page_paths() silently returned [] when WIKI_ROOT
    pointed at a regular file (Path.rglob() on a non-directory just yields
    nothing, no error) -- a real wiki looked indistinguishable from "no
    pages yet" instead of "misconfigured". write_page() failed too, but
    with an InvalidPagePathError that wrongly blamed the (perfectly valid)
    client-supplied page path."""
    fake_root = tmp_path / "not_a_dir"
    fake_root.write_text("I'm a file, not a directory")
    storage = LocalFileStorage(root=fake_root)

    with pytest.raises(StorageMisconfiguredError):
        storage.list_page_paths()
    with pytest.raises(StorageMisconfiguredError):
        storage.write_page("foo.md", "x", author="alice")


def test_root_that_does_not_exist_yet_is_fine(tmp_path: Path) -> None:
    """Regression guard for the fix above: a WIKI_ROOT that simply doesn't
    exist *yet* is the normal, supported first-run state (every write path
    creates it via mkdir(parents=True)) -- must NOT raise
    StorageMisconfiguredError."""
    storage = LocalFileStorage(root=tmp_path / "brand_new_root")
    assert storage.list_page_paths() == []
    written = storage.write_page("foo.md", "x", author="alice")
    assert written.content.strip() == "x"


def test_root_as_a_dangling_symlink_raises_storage_misconfigured_not_silently_empty(
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed HIGH round-34 audit finding: both
    `Path.exists()` and `Path.is_dir()` follow symlinks, so when
    WIKI_ROOT is a symlink whose TARGET has become unavailable (an
    unmounted network share, or a JuiceFS/Dropbox sync mount point
    that's momentarily gone -- this module's own docstring explicitly
    treats these as first-class scenarios), `root.exists()` returns
    False -- indistinguishable, using `exists()` alone, from the
    legitimate "root doesn't exist yet" first-run state. A page that was
    previously listed silently vanished from every listing (GET /pages,
    sidebar, tags, recent-changes, graph) with a normal 200 and zero
    indication anything was wrong, instead of the StorageMisconfiguredError
    this check exists to produce for exactly this class of failure."""
    root = tmp_path / "wiki"
    target = tmp_path / "real_wiki_data"
    target.mkdir()
    (target / "important-page.md").write_text("secret content")
    root.symlink_to(target)

    storage = LocalFileStorage(root=root, history_dirname=".srcs")
    # Sanity: the symlinked root works normally before the target
    # disappears.
    assert storage.list_page_paths() == ["important-page.md"]

    shutil.rmtree(target)

    with pytest.raises(StorageMisconfiguredError):
        storage._check_root_is_usable()
    with pytest.raises(StorageMisconfiguredError):
        storage.list_page_paths()


def test_check_root_is_usable_raises_storage_misconfigured_on_permission_denied(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed round-11 audit finding:
    `_check_root_is_usable()`'s `self.root.exists()`/`.is_dir()` calls were
    the one root-level check that hadn't been given the same OSError-safety
    treatment every page/history-level `.exists()` call in this class
    already has (round 10) -- an ancestor directory losing traverse
    permission (a real, already-documented scenario, not contrived) raised
    a bare, uncaught `PermissionError` instead of the graceful
    `StorageMisconfiguredError` every other root-level failure produces.
    Monkeypatched rather than a real `os.chmod` on an ancestor of
    `tmp_path`, since actually locking out an ancestor directory would also
    block pytest's own tmp_path cleanup."""

    def _raise(path: Path, **kwargs: bool) -> int:
        raise PermissionError("[Errno 13] Permission denied")

    monkeypatch.setattr(local_storage, "_mode", _raise)

    with pytest.raises(StorageMisconfiguredError):
        storage.list_page_paths()


def test_check_usable_raises_for_a_file_shaped_root(tmp_path: Path) -> None:
    """Regression test for a confirmed MEDIUM round-39 audit finding:
    check_usable() (main.py's new eager-startup entry point) must
    actually surface the same StorageMisconfiguredError
    _check_root_is_usable() alone already raises lazily -- verified
    directly here rather than only through main.py's own subprocess-based
    test (tests/test_main.py), since a call-site wiring mistake there
    could otherwise mask a genuine failure in this method itself."""
    bad_root = tmp_path / "file_not_dir"
    bad_root.write_text("not a directory\n")
    storage = LocalFileStorage(root=bad_root, history_dirname=".srcs")

    with pytest.raises(StorageMisconfiguredError):
        storage.check_usable()


def test_check_usable_raises_for_a_file_shaped_history_dir(tmp_path: Path) -> None:
    """Companion to the test above: the history_dirname half of
    check_usable(), not just root."""
    root = tmp_path / "wiki"
    root.mkdir()
    (root / ".srcs").write_text("not a directory\n")
    storage = LocalFileStorage(root=root, history_dirname=".srcs")

    with pytest.raises(StorageMisconfiguredError):
        storage.check_usable()


def test_check_usable_does_not_raise_for_a_root_that_does_not_exist_yet(tmp_path: Path) -> None:
    """Regression guard: a brand-new root that doesn't exist yet is the
    normal, supported first-run state -- check_usable() must not treat
    that the same as "exists but is the wrong kind of thing"."""
    storage = LocalFileStorage(root=tmp_path / "brand-new", history_dirname=".srcs")
    storage.check_usable()  # must not raise


def test_check_usable_does_not_raise_for_an_ordinary_already_used_root(storage: LocalFileStorage) -> None:
    """Regression guard: a normal, already-in-use wiki root must pass
    cleanly."""
    storage.write_page("hello.md", "hi\n", author="alice")
    storage.check_usable()  # must not raise


def test_check_usable_raises_for_a_read_only_root(tmp_path: Path) -> None:
    """Regression test for a confirmed LOW round-43 audit finding:
    check_usable() (and the lazy per-request equivalents in
    _normalize_rel_path()/list_page_paths()) only ever verified that
    WIKI_ROOT/history_dirname EXIST and are directories -- never that
    they're WRITABLE. A read-only-mounted volume or wrong-ownership
    directory passed every check cleanly (this app's own /health still
    reported 200, and every GET succeeded), while every single write
    then failed with a misleading, page-specific error instead of a
    clear deployment-level one at startup, exactly the class of
    misleading-failure-shape check_usable() otherwise already exists to
    eliminate (round 39) for every OTHER filesystem misconfiguration."""
    root = tmp_path / "readonly_root"
    root.mkdir()
    root.chmod(0o500)  # r-x for owner, no write bit
    try:
        storage = LocalFileStorage(root=root, history_dirname=".srcs")
        with pytest.raises(StorageMisconfiguredError):
            storage.check_usable()
    finally:
        root.chmod(0o700)  # restore so pytest's own tmp_path cleanup can remove it


def test_check_usable_raises_for_a_read_only_history_dir(tmp_path: Path) -> None:
    """Companion to the test above: the history_dirname half of
    check_usable(), not just root -- mirrors
    test_check_usable_raises_for_a_file_shaped_history_dir's own
    root-vs-history_dirname pairing."""
    root = tmp_path / "wiki"
    root.mkdir()
    history_dir = root / ".srcs"
    history_dir.mkdir()
    history_dir.chmod(0o500)
    try:
        storage = LocalFileStorage(root=root, history_dirname=".srcs")
        with pytest.raises(StorageMisconfiguredError):
            storage.check_usable()
    finally:
        history_dir.chmod(0o700)


def test_check_usable_raises_for_a_non_traversable_root(tmp_path: Path) -> None:
    """Regression test for a confirmed MEDIUM round-44 audit finding:
    the round-43 fix above only checked `os.W_OK`, not `os.X_OK` --
    POSIX requires BOTH write AND execute/traverse permission on a
    directory to create, remove, or rename an entry inside it, and
    `os.W_OK` alone does not imply `os.X_OK`. A directory with the
    write bit but not the traverse bit (mode 0o600 -- an unusual but
    real misconfiguration) passed check_usable() completely cleanly
    before this fix, right up until the first real write tried to
    actually create a file under it and failed with a misleading,
    page-specific OSError instead of a clear deployment-level one at
    startup -- the exact failure shape the round-43 fix exists to
    eliminate, just one permission bit short of catching it."""
    root = tmp_path / "nontraversable_root"
    root.mkdir()
    root.chmod(0o600)  # rw- for owner, no execute/traverse bit
    try:
        storage = LocalFileStorage(root=root, history_dirname=".srcs")
        with pytest.raises(StorageMisconfiguredError):
            storage.check_usable()
    finally:
        root.chmod(0o700)  # restore so pytest's own tmp_path cleanup can remove it


def test_check_usable_raises_for_a_non_traversable_history_dir(tmp_path: Path) -> None:
    """Companion to the test above: the history_dirname half of
    check_usable(), not just root -- mirrors
    test_check_usable_raises_for_a_read_only_history_dir's own
    root-vs-history_dirname pairing."""
    root = tmp_path / "wiki"
    root.mkdir()
    history_dir = root / ".srcs"
    history_dir.mkdir()
    history_dir.chmod(0o600)
    try:
        storage = LocalFileStorage(root=root, history_dirname=".srcs")
        with pytest.raises(StorageMisconfiguredError):
            storage.check_usable()
    finally:
        history_dir.chmod(0o700)


def test_list_page_paths_second_root_exists_check_also_raises_storage_misconfigured(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed round-11 audit finding:
    `list_page_paths()` looks for `self.root` a *second* time (after
    `_check_root_is_usable()`'s own, separately-fixed call) to decide
    whether to short-circuit to `[]` for a not-yet-created root -- this
    second call was still unguarded, so a permission error landing in the
    narrow window between the two calls (or a symlink loop that only
    manifests non-deterministically) could still crash the request with a
    raw, uncaught OSError. Simulated here by making only the *second* call
    to `_mode()` on `self.root` raise -- the first (inside
    `_check_root_is_usable()`) succeeds normally, isolating this specific
    call site from the one covered by the test above."""
    call_count = 0
    real_mode = local_storage._mode

    def _raise_on_second_call(path: Path, **kwargs: bool) -> int:
        nonlocal call_count
        if path == storage.root:
            call_count += 1
            if call_count == 2:
                raise PermissionError("[Errno 13] Permission denied")
        return real_mode(path, **kwargs)

    monkeypatch.setattr(local_storage, "_mode", _raise_on_second_call)

    with pytest.raises(StorageMisconfiguredError):
        storage.list_page_paths()
    assert call_count == 2, "test setup didn't isolate the second look at self.root as intended"


# -- regression tests for round-12 audit findings ------------------------


def test_write_page_seeds_pre_existing_content_before_first_edit(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed CRITICAL round-12 audit finding:
    write_page() used to silently destroy the pre-existing content of a
    page placed directly on disk (never went through write_page, so it has
    no .srcs history yet -- e.g. synced in via Dropbox/JuiceFS, a workflow
    this module's own docstring explicitly supports). The built-in Edit-and-
    Save UI sends no If-Match/If-None-Match headers at all, so this was the
    normal, first-time-editing-an-imported-page path, not a corner case:
    with no prior history to compare against, write_page() fell straight
    into SimpleRCS's "First Commit Case" and committed only the NEW content,
    permanently losing whatever was on disk with zero trace. delete_page()
    already had the identical seed-before-write handling for this exact
    precondition shape (no history_exists, but a live .md file with real
    content) -- this mirrors it for the edit path too."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "imported.md").write_text("# Original imported content\n\nThis took hours to write.\n")
    # confirm: no .srcs history yet -- get_history() correctly returns an
    # empty list for this exact "live file, no history yet" state as of
    # round 20 (previously, and incorrectly, PageNotFoundError; see
    # test_get_history_of_a_live_page_with_no_srcs_history_yet_is_empty_not_404
    # for that fix's own dedicated regression test), not the page actually
    # being missing -- read_page("imported.md") a few lines below already
    # proves the page itself is very much there.
    assert storage.get_history("imported.md") == []

    storage.write_page("imported.md", "accidentally typo-fixed one word\n", author="alice", message="typo fix")

    history = storage.get_history("imported.md")
    assert len(history) == 2, "the pre-existing content must be seeded as a real version, not discarded"
    original = storage.get_version("imported.md", history[-1].version)
    assert "This took hours to write." in original.content
    head = storage.read_page("imported.md")
    assert head.content.strip() == "accidentally typo-fixed one word"


def test_write_page_with_no_pre_existing_live_file_is_unaffected_by_seeding_fix(storage: LocalFileStorage) -> None:
    """Regression guard for the fix above: an ordinary brand-new page (no
    live .md file on disk at all yet) must still get exactly one history
    entry -- the seeding logic must only fire when a live file with real
    content already exists, not on every no-history write."""
    written = storage.write_page("brand-new.md", "hello\n", author="alice")
    history = storage.get_history("brand-new.md")
    assert len(history) == 1
    assert written.content.strip() == "hello"


def test_delete_page_unlink_failure_raises_invalid_page_path_not_a_bare_oserror(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed round-12 audit finding: delete_page()'s
    final page_path.unlink() call was the one filesystem touchpoint in this
    class left unwrapped by try/except OSError -- every other one (the
    _safe_exists() calls, write_page's own mkdir+_atomic_write) already
    degrades to a clean, typed error. The '[deleted]' tombstone is already
    durably committed to history by the time unlink() runs, so a permission
    error there (the containing directory losing write/execute permission,
    or an external sync tool removing it concurrently) used to propagate as
    a raw, unmapped exception -- this app has no generic OSError handler --
    while history already claimed the page was deleted even though the live
    file was never actually removed."""
    storage.write_page("locked/secret.md", "content\n", author="alice")
    locked_dir = tmp_path / "wiki" / "locked"
    os.chmod(locked_dir, 0o555)  # noqa: S103 -- read+execute only, deliberately no write (test setup, not prod)
    try:
        with pytest.raises(InvalidPagePathError):
            storage.delete_page("locked/secret.md", author="alice")
    finally:
        os.chmod(locked_dir, 0o755)  # noqa: S103 -- test-only cleanup, not production file permissions


def test_list_page_paths_excludes_dot_prefixed_hidden_files(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed round-12 audit finding:
    list_page_paths() only filtered out the exact `history_dirname` segment
    -- unlike _normalize_rel_path(), it never rejected *any* dot-prefixed
    segment. Path.rglob(), unlike shell globbing, DOES match dotfiles under
    a bare "*" pattern, so a hidden .md file dropped directly under
    WIKI_ROOT (a common POSIX "private"/"draft" convention, and this
    module's own docstring explicitly supports pages placed on disk outside
    the API) used to be listed everywhere (GET /pages, the sidebar on every
    HTML page, tag/backlink/graph views) while every single-page operation
    (read/write/delete/history) 400s on it via _normalize_rel_path's own
    dot-segment rejection -- permanently visible, yet a dead link
    everywhere else."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / ".draft.md").write_text("secret draft\n")
    (storage.root / "normal.md").write_text("normal page\n")

    paths = storage.list_page_paths()

    assert paths == ["normal.md"]
    with pytest.raises(InvalidPagePathError):
        storage.read_page(".draft.md")


# -- regression tests for round-13 audit findings ------------------------


def test_directory_named_like_a_page_is_excluded_and_does_not_crash(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed round-13 audit finding: writing a
    nested page like "foo.md/bar.md" creates a real directory literally
    named "foo.md" (via mkdir(parents=True)). Before this fix,
    list_page_paths()'s rglob("*.md") had no is_file() filter (Path.rglob
    matches directories too), so that directory was listed as a real page
    everywhere -- and _safe_exists() only called .exists() (true for
    directories too), so read_page()/write_page()'s seed-read/
    delete_page()'s seed-read all crashed with an unhandled
    IsADirectoryError once .read_text() was called on it. _safe_exists()
    now checks is_file(), and list_page_paths() also filters non-files at
    the source."""
    storage.write_page("foo.md/bar.md", "hello", author="alice")

    paths = storage.list_page_paths()
    assert paths == ["foo.md/bar.md"]
    assert storage.page_exists("foo.md") is False

    with pytest.raises(PageNotFoundError):
        storage.read_page("foo.md")
    with pytest.raises(InvalidPagePathError):
        storage.write_page("foo.md", "x", author="alice")  # _atomic_write's existing OSError handling
    with pytest.raises(PageNotFoundError):
        storage.delete_page("foo.md", author="alice")

    # Must not crash even though "foo.md" (a directory) is on-disk within
    # the same tree get_backlinks()/get_link_graph() scan.
    assert storage.get_backlinks("foo.md/bar.md") == []


def test_write_page_if_match_wildcard_succeeds_against_a_live_no_history_page(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed CRITICAL/major round-13 audit finding
    (found independently by two dimensions): write_page()'s If-Match check
    unconditionally rejected every If-Match value -- including the RFC-
    correct wildcard "*" -- for a page with no .srcs history yet but a
    real live .md file (the "directly placed on disk" scenario this
    module's docstring documents). RFC 7232 §3.1 says "*" MUST succeed
    whenever the resource has ANY current representation -- and this page
    demonstrably does (read_page() succeeds and reports version "")."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "imported.md").write_text("hello\n")
    assert storage.read_page("imported.md").version == ""

    written = storage.write_page("imported.md", "edited\n", author="alice", if_match="*")
    assert written.content.strip() == "edited"


def test_write_page_if_match_exact_empty_etag_succeeds_against_a_live_no_history_page(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: a client faithfully echoing back
    the exact `""` version GET just returned for a live-but-history-less
    page must also succeed, not just the wildcard form."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "imported.md").write_text("hello\n")

    written = storage.write_page("imported.md", "edited\n", author="alice", if_match="")
    assert written.content.strip() == "edited"


def test_write_page_if_match_trailing_comma_does_not_bypass_the_precondition(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-37 audit finding:
    _if_match_satisfied() split on "," and OR'd the comparison across
    every part with no filtering -- a trailing comma (a real, non-exotic
    client artifact, e.g. `",".join(tags + [""])`) left a blank segment
    in the list, and _unquote_etag("") returns "" unchanged -- a value
    this app deliberately treats as the LEGITIMATE current version of a
    live page with no .srcs history yet (round 13). That blank segment
    silently injected an always-matching "" candidate alongside the
    client's real (non-matching) tag, satisfying the WHOLE precondition
    regardless of what the real tag said."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "direct.md").write_text("original content\n")

    with pytest.raises(PageConflictError):
        storage.write_page("direct.md", "overwritten!\n", author="alice", if_match='"9.9",')

    assert storage.read_page("direct.md").content == "original content\n"


def test_delete_page_if_match_trailing_comma_does_not_bypass_the_precondition(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the identical bypass reproduces
    on delete_page()'s own If-Match check."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "direct2.md").write_text("original content\n")

    with pytest.raises(PageConflictError):
        storage.delete_page("direct2.md", author="alice", if_match='"9.9",')

    assert storage.page_exists("direct2.md")


def test_write_page_if_match_leading_comma_does_not_bypass_the_precondition(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: a LEADING comma (blank segment
    first) must be filtered the same way a trailing one is."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "direct3.md").write_text("original content\n")

    with pytest.raises(PageConflictError):
        storage.write_page("direct3.md", "overwritten!\n", author="alice", if_match=',"9.9"')


def test_if_none_match_trailing_comma_does_not_bypass_the_precondition(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the identical bypass class
    reproduces for If-None-Match too -- a trailing comma must not let a
    blank segment silently satisfy the create-only-style precondition
    for a live-no-history page whose real version genuinely is ""."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "direct4.md").write_text("original content\n")

    with pytest.raises(PageConflictError):
        storage.write_page("direct4.md", "overwritten!\n", author="alice", if_none_match='"",')


def test_write_page_if_match_still_fails_for_a_page_that_truly_does_not_exist(
    storage: LocalFileStorage,
) -> None:
    """Regression guard: the fix above must not accidentally start
    accepting If-Match on a page with NEITHER history NOR a live file --
    that page genuinely has no representation, so any If-Match, including
    "*", must still fail."""
    with pytest.raises(PageConflictError):
        storage.write_page("brand-new.md", "x", author="alice", if_match="*")


def test_write_page_if_none_match_specific_etag_rejects_matching_write(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed minor round-13 audit finding:
    If-None-Match was only ever compared against the literal wildcard "*"
    -- a specific-etag If-None-Match value (valid per RFC 7232 §3.2's
    1#entity-tag grammar) was silently ignored, the write proceeding
    unconditionally as if the header were absent."""
    written = storage.write_page("a.md", "v1\n", author="alice", if_none_match="*")
    assert written.version == "1.0"

    with pytest.raises(PageConflictError):
        storage.write_page("a.md", "v2\n", author="alice", if_none_match="1.0")

    # A non-matching specific etag must NOT block the write.
    written2 = storage.write_page("a.md", "v3\n", author="alice", if_none_match="9.9")
    assert written2.content.strip() == "v3"


def test_write_page_conflict_error_reports_a_normalized_expected_version(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed minor round-13/14 audit finding:
    PageConflictError's `expected_version` field used to echo back the
    raw, still-quoted If-Match header value verbatim (quotes and all),
    while `current_version` is always a clean unquoted version string --
    the two fields meant to be directly comparable ended up in different
    formats depending purely on how the client formatted its own
    header."""
    storage.write_page("a.md", "v1\n", author="alice")  # version 1.0

    with pytest.raises(PageConflictError) as exc_info:
        storage.write_page("a.md", "v2\n", author="alice", if_match='"9.9"')
    assert exc_info.value.expected_version == "9.9"  # not '"9.9"'


def test_write_page_conflict_error_preserves_the_weak_tag_marker_in_expected_version(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed round-35 audit finding: a WEAK-
    tagged If-Match candidate used to have its `W/` prefix silently
    stripped from the displayed `expected_version` the same way a
    strong candidate's quotes are -- but round 27 already established
    that a weak validator can NEVER satisfy If-Match's STRONG comparison,
    regardless of its unwrapped value, so stripping the one marker that
    explains the rejection made `expected_version` come out IDENTICAL to
    `current_version` whenever the weak candidate's unwrapped value
    happened to match -- a self-contradicting 412 response (no `X != Y`
    at all) that discarded the real rejection reason."""
    storage.write_page("a.md", "v1\n", author="alice")  # version 1.0

    with pytest.raises(PageConflictError) as exc_info:
        storage.write_page("a.md", "v2\n", author="alice", if_match='W/"1.0"')
    # The real current version IS "1.0" -- a weak candidate whose
    # unwrapped value exactly matches it still correctly 412s (round 27),
    # and expected_version must now stay visibly distinct from
    # current_version instead of silently collapsing to the same value.
    assert exc_info.value.expected_version == 'W/"1.0"'
    assert exc_info.value.current_version == "1.0"
    assert exc_info.value.expected_version != exc_info.value.current_version


def test_write_page_conflict_error_wildcard_expected_version_is_unaffected(storage: LocalFileStorage) -> None:
    """Regression guard: the fix above must not touch the wildcard case --
    "*" IS itself the literal expected value, not something to unquote."""
    with pytest.raises(PageConflictError) as exc_info:
        storage.write_page("brand-new.md", "x", author="alice", if_match="*")
    assert exc_info.value.expected_version == "*"


# -- regression tests for round-14 audit findings ------------------------


def test_get_backlinks_ignores_a_symlink_that_escapes_the_wiki_root(storage: LocalFileStorage, tmp_path: Path) -> None:
    """Regression test for a confirmed major/security round-14 audit
    finding: get_backlinks()/get_link_graph() never applied the same
    symlink-escape check _normalize_rel_path() enforces for every single-
    page operation -- a symlink placed under WIKI_ROOT pointing OUTSIDE
    root was listed by list_page_paths() as a normal page and its content
    silently scanned for #tags/[[wikilinks]], even though reading it
    directly is correctly refused with 'path escapes the wiki root'."""
    outside = tmp_path / "outside_secret.md"
    outside.write_text("#confidential secret info [[somepage]]\n")
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "innocuous.md").symlink_to(outside)
    storage.write_page("somepage.md", "hello [[innocuous]]\n", author="alice")

    assert "innocuous.md" not in storage.list_page_paths()
    assert storage.get_backlinks("somepage.md") == []
    graph = storage.get_link_graph()
    assert "innocuous.md" not in graph.nodes
    assert "innocuous.md" not in graph.page_tags

    with pytest.raises(InvalidPagePathError):
        storage.read_page("innocuous.md")


def test_get_backlinks_still_works_for_a_normal_symlink_free_page(storage: LocalFileStorage) -> None:
    """Regression guard: the fix above must not break ordinary backlinks
    between two real, non-symlinked pages."""
    storage.write_page("target.md", "hello\n", author="alice")
    storage.write_page("source.md", "See [[target]].\n", author="alice")
    assert storage.get_backlinks("target.md") == ["source.md"]


def test_head_meta_handles_a_directory_at_the_history_path_without_crashing(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed CRITICAL round-14 audit finding:
    _head_meta() checked history_path.exists() (true for a directory too)
    instead of the is_file()-based check every sibling call site already
    uses, so when the .srcs history path collides with a directory (a
    nested page like "foo.md.srcs/something.md" creates
    root/.srcs/foo.md.srcs/ as a real directory) it fell through to an
    unguarded SimpleRCS(str(history_path)) construction that crashed with
    an uncaught IsADirectoryError -- taking down not just one page's read
    but the entire site-wide page listing (list_pages(), which calls
    _head_meta() for every page).

    Round 40 made writing "foo.md.srcs/something.md" through the API
    itself impossible (see _check_no_history_directory_collision's own
    preventive check) -- but the underlying round-14 defense-in-depth
    this test guards still matters for the SAME collision shape arriving
    another way (a directory placed directly on disk, e.g. by an external
    sync tool or content that predates round 40's fix -- this module's
    own docstring already treats "content placed directly on disk" as a
    first-class scenario), so the collision is constructed directly on
    the filesystem here instead of via storage.write_page()."""
    storage.root.mkdir(parents=True, exist_ok=True)
    nested_history = storage.root / storage.history_dirname / "foo.md.srcs" / "something.md.srcs"
    nested_history.parent.mkdir(parents=True, exist_ok=True)
    # A real SimpleRCS-committed file, not hand-crafted content -- same
    # "simulate something other than write_page() having placed this"
    # pattern used elsewhere in this file (see
    # test_get_version_refuses_to_trust_a_head_that_looks_corrupted's own
    # comment) for content this class's own precondition/corruption
    # guards would otherwise refuse to build on top of via the API.
    rcs = SimpleRCS(str(nested_history))
    try:
        rcs.commit("nested\n", author="alice", log="")
    finally:
        LocalFileStorage._close(rcs, "foo.md.srcs/something.md")
    (storage.root / "foo.md.srcs").mkdir(parents=True, exist_ok=True)
    (storage.root / "foo.md.srcs" / "something.md").write_text("nested")
    (storage.root / "foo.md").write_text("live content placed directly")

    page = storage.read_page("foo.md")
    assert page.content == "live content placed directly"
    assert page.version == ""

    pages = storage.list_pages()
    assert {p.path for p in pages} == {"foo.md", "foo.md.srcs/something.md"}


# -- regression tests for round-15 audit findings ------------------------

_SIMPLE_RCS_TRIGGER_CONTENT = "Thanks whoever @admin helped with this driver update.\n"


def test_read_page_unreadable_but_stat_able_file_raises_storage_access_error(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed major round-15 audit finding:
    read_page() only caught UnicodeDecodeError around the live-file read,
    not the broader OSError _safe_exists() itself is hardened against --
    a file that is_file()-succeeds (only needs directory search
    permission) but can't actually be opened (permissions restricted on
    the file itself, not just its containing directory) crashed
    unmapped. tag_view()'s per-page loop already had an `except
    StorageAccessError` specifically for this class of failure (added
    round 12) -- it was dead code for this trigger until this fix."""
    storage.write_page("locked.md", "secret\n", author="alice")
    page_path = tmp_path / "wiki" / "locked.md"
    os.chmod(page_path, 0o000)
    try:
        with pytest.raises(StorageAccessError):
            storage.read_page("locked.md")
    finally:
        os.chmod(page_path, 0o644)  # noqa: S103


def test_write_page_seed_read_unreadable_file_raises_storage_access_error_not_data_loss(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed major round-15 audit finding:
    write_page()'s seed-before-write read of a pre-existing live file
    (no .srcs history yet) only caught UnicodeDecodeError, not OSError --
    an unreadable-but-stat-able file crashed the PUT unmapped. Critically,
    this must ABORT (StorageAccessError), not silently fall back to
    "proceed without seeding" the way the UnicodeDecodeError case does:
    unlike that case, the content here genuinely exists and is readable
    under normal conditions, so silently proceeding would destroy it --
    exactly the data-loss bug this seeding mechanism exists to prevent."""
    storage.root.mkdir(parents=True, exist_ok=True)
    page_path = storage.root / "imported.md"
    page_path.write_text("original content\n")
    os.chmod(page_path, 0o000)
    try:
        with pytest.raises(StorageAccessError):
            storage.write_page("imported.md", "new content\n", author="alice")
    finally:
        os.chmod(page_path, 0o644)  # noqa: S103
    assert page_path.read_text() == "original content\n"  # untouched, not overwritten


def test_delete_page_seed_read_unreadable_file_raises_storage_access_error_not_data_loss(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed major round-15 audit finding: the
    identical OSError gap as write_page's own seed-read, in delete_page()'s
    seed-before-tombstone read. Must abort before the tombstone is
    committed or the live file is unlinked, for the same data-loss reason."""
    storage.root.mkdir(parents=True, exist_ok=True)
    page_path = storage.root / "imported.md"
    page_path.write_text("original content\n")
    os.chmod(page_path, 0o000)
    try:
        with pytest.raises(StorageAccessError):
            storage.delete_page("imported.md", author="alice")
    finally:
        os.chmod(page_path, 0o644)  # noqa: S103
    assert page_path.exists()  # never unlinked


def test_write_page_seed_commit_corruption_aborts_without_losing_content(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed CRITICAL round-15 audit finding:
    write_page()'s pre-existing-content seed commit was never checked for
    SimpleRCS's known silent HEAD-detection corruption bug (content
    containing a word ending in "...ver" immediately followed by an
    "@mention") the way the FINAL content commit already is -- so if the
    PRE-EXISTING content (not the caller's new edit) triggers it, the
    seed commit silently corrupts and the original content becomes
    permanently unrecoverable from history, while the edit itself still
    "succeeds" and overwrites the live file. Must now abort with
    StorageCorruptionError before the live file is ever touched."""
    storage.root.mkdir(parents=True, exist_ok=True)
    page_path = storage.root / "notes.md"
    page_path.write_text(_SIMPLE_RCS_TRIGGER_CONTENT)

    with pytest.raises(StorageCorruptionError):
        storage.write_page("notes.md", "A perfectly ordinary new revision.\n", author="alice")

    # The live file must be untouched -- the original (trigger) content
    # must still be there, not overwritten with the new edit.
    assert page_path.read_text() == _SIMPLE_RCS_TRIGGER_CONTENT


def test_delete_page_seed_commit_corruption_aborts_without_losing_content(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed CRITICAL round-15 audit finding: the
    identical unchecked-seed-commit-corruption gap as write_page's, in
    delete_page()'s own seed-before-tombstone commit. Left unchecked, a
    corrupted seed commit collides its version number with the tombstone
    committed right after it, and since delete_page() also unlinks the
    live file, the corrupted, unrecoverable seed would be the ONLY copy
    of the content anywhere -- true, silent, permanent data loss with the
    DELETE still reporting success. Must now abort before the tombstone
    is committed or the live file is unlinked."""
    storage.root.mkdir(parents=True, exist_ok=True)
    page_path = storage.root / "notes.md"
    page_path.write_text(_SIMPLE_RCS_TRIGGER_CONTENT)

    with pytest.raises(StorageCorruptionError):
        storage.delete_page("notes.md", author="alice")

    assert page_path.exists()  # never unlinked
    assert page_path.read_text() == _SIMPLE_RCS_TRIGGER_CONTENT


# -- regression tests for round-16 audit findings ------------------------


def test_write_page_osr_abort_removes_stray_history_file_so_retry_still_seeds(
    storage: LocalFileStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed CRITICAL round-16 audit finding:
    round 15's OSError-abort fix for write_page()'s seed-read didn't undo
    SimpleRCS's own side effect of already having physically created
    `history_path` (a real, empty-except-for-its-header file) the moment
    it was constructed, before the seed-read that can raise OSError ever
    ran. Left behind, that stray file makes `history_exists` report True
    on the page's NEXT write_page() call -- a natural retry after seeing
    a transient error -- silently skipping the seed branch entirely and
    permanently losing the pre-existing content anyway, on the retry."""
    storage.root.mkdir(parents=True, exist_ok=True)
    page_path = storage.root / "dropped.md"
    page_path.write_text("Original content here.\n")

    # `Path.open`, not `Path.read_text` -- round 51 moved the capture's read
    # onto an explicit `open()` so it can `os.fstat()` the descriptor it read
    # from. Injecting on `read_text` after that landed simply never fired, and
    # this test passed while exercising nothing.
    #
    # `PermissionError` specifically, and it matters: round 51 also split
    # `FileNotFoundError` out of this abort (an external `rsync --delete` is
    # not a reason to refuse a write), so ENOENT no longer reaches it. EACCES
    # is the shape the abort is actually for.
    real_open = Path.open
    call_count = 0

    def flaky_open(self, *args, **kwargs):
        nonlocal call_count
        if self == page_path:
            call_count += 1
            if call_count == 1:
                raise PermissionError("simulated transient error")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    with pytest.raises(StorageAccessError):
        storage.write_page("dropped.md", "New content\n", author="tester")
    monkeypatch.undo()

    history_path = tmp_path / "wiki" / ".srcs" / "dropped.md.srcs"
    assert not history_path.exists(), "stray zero-commit history file was not cleaned up"

    # Retry (transient fault now gone) -- must still seed the original content.
    storage.write_page("dropped.md", "New content\n", author="tester")
    history = storage.get_history("dropped.md")
    assert len(history) == 2
    assert storage.get_version("dropped.md", history[-1].version).content == "Original content here.\n"


def test_delete_page_osr_abort_removes_stray_history_file_so_retry_still_seeds(
    storage: LocalFileStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for the identical CRITICAL round-16 finding, in
    delete_page()'s own seed-read OSError-abort path."""
    storage.root.mkdir(parents=True, exist_ok=True)
    page_path = storage.root / "dropped.md"
    page_path.write_text("Original content here.\n")

    # `Path.open`, not `Path.read_text` -- round 51 moved the capture's read
    # onto an explicit `open()` so it can `os.fstat()` the descriptor it read
    # from. Injecting on `read_text` after that landed simply never fired, and
    # this test passed while exercising nothing.
    #
    # `PermissionError` specifically, and it matters: round 51 also split
    # `FileNotFoundError` out of this abort (an external `rsync --delete` is
    # not a reason to refuse a write), so ENOENT no longer reaches it. EACCES
    # is the shape the abort is actually for.
    real_open = Path.open
    call_count = 0

    def flaky_open(self, *args, **kwargs):
        nonlocal call_count
        if self == page_path:
            call_count += 1
            if call_count == 1:
                raise PermissionError("simulated transient error")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky_open)
    with pytest.raises(StorageAccessError):
        storage.delete_page("dropped.md", author="tester")
    monkeypatch.undo()

    history_path = tmp_path / "wiki" / ".srcs" / "dropped.md.srcs"
    assert not history_path.exists(), "stray zero-commit history file was not cleaned up"

    # Retry -- must still seed the original content before the tombstone.
    storage.delete_page("dropped.md", author="tester")
    history = storage.get_history("dropped.md")
    assert len(history) == 2
    assert storage.get_version("dropped.md", history[-1].version).content == "Original content here.\n"


def test_get_version_of_ambiguous_colliding_version_number_raises_storage_corruption(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed CRITICAL round-16 audit finding:
    get_version()/diff_versions() had no defense against SimpleRCS's
    known silent HEAD-detection corruption bug, unlike write_page's main
    and seed commits -- a corrupted historical entry (e.g. left over from
    before round 15's write_page checks existed, or restored/migrated
    from elsewhere) could make SimpleRCS generate the SAME "ver" string
    for two genuinely different entries, and entries_by_version's plain
    dict comprehension would silently keep only one, serving the wrong
    entry's content under the requested version number with a normal
    200 and no error at all."""
    storage.write_page("a.md", "placeholder\n", author="alice", message="v1")

    srcs_path = storage.root / ".srcs" / "a.md.srcs"

    # The two follow-up commits go straight through SimpleRCS, NOT
    # storage.write_page() -- round 19 taught write_page() to refuse to
    # build on top of a corrupted HEAD peek (the exact "history left
    # behind by something other than this codebase's own write_page(),
    # e.g. restored from a backup or migrated from elsewhere" scenario
    # this test's own docstring already describes), so reproducing the
    # collision now requires simulating that "something else" directly.
    rcs = SimpleRCS(str(srcs_path))
    try:
        rcs.commit("v2, totally unrelated content\n", author="alice", log="v2")
        rcs.commit("v3, final content\n", author="alice", log="v3")
    finally:
        LocalFileStorage._close(rcs, "a.md")

    # simple_rcs before 0.2.0 numbered two entries alike after misreading a
    # HEAD block; the version in use does not, so the file is edited into that
    # state.
    raw = srcs_path.read_text()
    assert raw.count("ver @1.1@;") == 1
    srcs_path.write_text(raw.replace("ver @1.1@;", "ver @1.0@;"))

    with pytest.raises(StorageCorruptionError):
        storage.get_version("a.md", "1.0")
    with pytest.raises(StorageCorruptionError):
        storage.diff_versions("a.md", "1.0", "1.1")


def test_lock_for_shares_the_same_lock_across_unicode_normalization_forms(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-16 audit finding:
    _lock_for() keyed its per-page lock table on the raw, non-NFC-
    normalized rel_path string -- so two Unicode-canonically-equivalent
    but differently-composed spellings of the same page name (e.g.
    precomposed "e"+acute vs. "e" + a combining acute accent -- routinely
    produced by different IME/OS/keyboard layers) got two independent
    Lock objects, even though they address the identical file on a
    normalization-folding filesystem (macOS's default APFS, various
    network/cloud-sync mounts) -- silently defeating the serialization
    this per-page lock table exists to provide."""
    nfc = unicodedata.normalize("NFC", "café.md")
    nfd = unicodedata.normalize("NFD", "café.md")
    assert nfc != nfd  # sanity: genuinely different code points

    lock_nfc = storage._lock_for(storage._normalize_rel_path(nfc))
    lock_nfd = storage._lock_for(storage._normalize_rel_path(nfd))
    assert lock_nfc is lock_nfd


def test_get_backlinks_and_get_link_graph_scale_past_a_few_hundred_pages(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-16 audit finding:
    markup.resolve_target_path() used to re-derive its whole NFC-
    normalized lookup structure from scratch on every single call -- and
    it's called once per wikilink, from get_backlinks() (once per link of
    every OTHER page scanned) and get_link_graph() (same pattern) -- so
    an already-accepted O(P) per-request cost (docs/SPEC.md's own
    explicit "tens to hundreds of pages, this is fine" sign-off) became
    O(P^2 x L) in practice. markup.build_target_index() is now built ONCE
    per get_backlinks()/get_link_graph() call and reused across every
    link. A generous ceiling (not a tight bound) at a page count near the
    top of SPEC's own accepted range, generous enough to not be flaky on
    slow CI hardware but tight enough to catch a full quadratic
    regression (which would blow well past it, not just miss narrowly)."""
    import random
    import time

    storage.root.mkdir(parents=True, exist_ok=True)
    rng = random.Random(42)  # noqa: S311 -- test fixture data, not cryptographic use
    names = [f"Page{i}.md" for i in range(400)]
    for name in names:
        others = rng.sample(names, 5)
        content = "\n".join(f"See [[{o[:-3]}]]" for o in others)
        (storage.root / name).write_text(content)

    start = time.process_time()
    storage.get_backlinks("Page0.md")
    storage.get_link_graph()
    elapsed = time.process_time() - start
    assert elapsed < 2.0, f"took {elapsed:.2f}s -- looks like the O(P^2) regressed"


# -- regression tests for round-17 audit findings ------------------------


def test_delete_page_history_path_directory_collision_raises_invalid_page_path(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-17 audit finding:
    write_page() wraps its history_path.parent.mkdir()/SimpleRCS()
    construction in try/except OSError, mapping a filesystem rejection
    (e.g. a directory occupying the expected history-file path) to a
    clean InvalidPagePathError -- delete_page() performed the identical
    construction with no guard at all. Reachable without mocking: writing
    a nested page "foo.md.srcs/something.md" legitimately creates
    "root/.srcs/foo.md.srcs" as a real directory (to hold
    "something.md.srcs" underneath it); deleting an unrelated,
    directly-placed "foo.md" (no history yet) then hits that same
    directory as its own expected flat history-file path, and opening a
    directory as a file crashed the whole DELETE request with an
    uncaught IsADirectoryError -- permanently, since every retry hit the
    identical crash.

    Round 40 made writing "foo.md.srcs/something.md" through the API
    itself impossible (see _check_no_history_directory_collision's own
    preventive check) -- the collision is constructed directly on the
    filesystem here instead, matching the identical adaptation
    test_head_meta_handles_a_directory_at_the_history_path_without_crashing
    needed for the same reason: the underlying defense this test guards
    still matters for a directory placed directly on disk (e.g. an
    external sync tool, or content that predates round 40's fix)."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "foo.md").write_text("original content")

    nested_history = storage.root / storage.history_dirname / "foo.md.srcs" / "something.md.srcs"
    nested_history.parent.mkdir(parents=True, exist_ok=True)
    rcs = SimpleRCS(str(nested_history))
    try:
        rcs.commit("nested page content\n", author="alice", log="")
    finally:
        LocalFileStorage._close(rcs, "foo.md.srcs/something.md")
    (storage.root / "foo.md.srcs").mkdir(parents=True, exist_ok=True)
    (storage.root / "foo.md.srcs" / "something.md").write_text("nested page content")
    assert (storage.root / ".srcs" / "foo.md.srcs").is_dir()

    with pytest.raises(InvalidPagePathError):
        storage.delete_page("foo.md", author="alice")


def test_write_page_bare_oserror_from_simplercs_commit_raises_storage_access_error(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed major round-17 audit finding:
    SimpleRCS's own commit()/checkout()/log()/diff() operate on a real
    open file handle with no internal OSError handling of their own --
    a disk-full write or a transient I/O error on a synced/network mount
    (both scenarios this module's own docstring already treats as real)
    used to raise a bare, unmapped OSError past every call site in this
    file, none of which caught anything but SimpleRCSCorruptionError."""
    from simple_rcs.simple_rcs import SimpleRCS

    monkeypatch.setattr(SimpleRCS, "commit", lambda *a, **kw: (_ for _ in ()).throw(OSError(28, "No space left")))
    with pytest.raises(StorageAccessError):
        storage.write_page("test.md", "hello world", author="alice")


def test_delete_page_bare_oserror_from_simplercs_commit_raises_storage_access_error(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for the identical major round-17 finding, in
    delete_page()'s own use of SimpleRCS.commit()."""
    from simple_rcs.simple_rcs import SimpleRCS

    storage.write_page("test.md", "hello world", author="alice")
    monkeypatch.setattr(SimpleRCS, "commit", lambda *a, **kw: (_ for _ in ()).throw(OSError(28, "No space left")))
    with pytest.raises(StorageAccessError):
        storage.delete_page("test.md", author="alice")


def test_get_history_bare_oserror_from_simplercs_log_raises_storage_access_error(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for the identical major round-17 finding, in
    get_history()'s own use of SimpleRCS.log()."""
    from simple_rcs.simple_rcs import SimpleRCS

    storage.write_page("test.md", "hello world", author="alice")
    monkeypatch.setattr(SimpleRCS, "log", lambda *a, **kw: (_ for _ in ()).throw(OSError(5, "I/O error")))
    with pytest.raises(StorageAccessError):
        storage.get_history("test.md")


def test_unique_id_amortized_cost_stays_flat_across_many_collisions() -> None:
    """Regression test for a confirmed major round-17 audit finding:
    unique_id() always restarted its collision search at "_1" on every
    call, re-scanning every previously-generated suffix for the same base
    string before finding a free one -- n calls sharing one base string
    did sum(1..n) = O(n^2) total work, not O(n). Reachable from ordinary
    content: a changelog-style page with many identically-titled
    headings, or many paragraphs sharing the same block-id marker. This
    measures wall-clock growth directly rather than asserting a specific
    complexity class -- doubling n should roughly double the time (linear),
    not quadruple it (quadratic)."""
    import time

    from moziwiki.markup import unique_id

    def time_n_collisions(n: int) -> float:
        used: set[str] = set()
        counters: dict[str, int] = {}
        start = time.process_time()
        for _ in range(n):
            unique_id("same", used, counters)
        return time.process_time() - start

    # Warm up (first call classes/imports, avoid measuring cold-start cost).
    time_n_collisions(100)

    small = time_n_collisions(2000)
    large = time_n_collisions(8000)  # 4x the input
    # Quadratic growth would be ~16x; a generous 6x ceiling (not a tight
    # bound) comfortably distinguishes "still O(n)" from "regressed to
    # O(n^2)" without being flaky on slow CI hardware.
    assert large < max(small * 6, 0.5), f"small={small:.4f}s large={large:.4f}s -- looks like the O(n^2) regressed"


def test_unique_id_still_detects_explicit_literal_id_collision_with_counters() -> None:
    """Regression guard for the fix above: the `counters` fast-path must
    NOT weaken the cross-kind collision guarantee unique_id's own
    docstring documents -- an explicit literal id colliding with the
    counter's current position must still be detected and skipped past,
    not silently minted as a duplicate."""
    from moziwiki.markup import unique_id

    used: set[str] = set()
    counters: dict[str, int] = {}
    assert unique_id("foo", used, counters) == "foo"
    assert unique_id("foo", used, counters) == "foo_1"
    # An explicit literal "foo_2" sneaks into used_ids directly (as if a
    # different candidate had already claimed it) before the next
    # auto-generated collision for "foo" is resolved.
    used.add("foo_2")
    assert unique_id("foo", used, counters) == "foo_3"  # not "foo_2" -- already taken
    assert len({"foo", "foo_1", "foo_2", "foo_3"}) == 4


# -- regression tests for round-18 audit findings ------------------------


def test_get_history_of_ambiguous_colliding_version_number_raises_storage_corruption(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-18 audit finding:
    get_history() had no defense against SimpleRCS's silent HEAD-detection
    corruption bug, unlike every sibling method (write_page, delete_page,
    get_version, diff_versions) -- so GET /pages/{path}/history could
    return 200 with fabricated/duplicate history rows, including for a
    page write_page() itself already rejected (a poisoned commit MESSAGE
    can trigger this on a write that's otherwise correctly refused, since
    the corrupted .srcs block is already durably written by the time
    write_page()'s own round-trip check aborts the request)."""
    storage.write_page("test.md", "Hello world, benign content.\n", author="alice", message="v1")

    srcs_path = storage.root / ".srcs" / "test.md.srcs"
    # Straight through SimpleRCS, NOT storage.write_page() -- round 19
    # taught write_page() to refuse to build on top of a corrupted HEAD
    # peek (this is exactly that scenario: the corruption was injected by
    # something other than this codebase's own write_page(), same as a
    # restored backup or a page migrated in from elsewhere).
    rcs = SimpleRCS(str(srcs_path))
    try:
        rcs.commit("v2, totally unrelated content\n", author="alice", log="v2")
    finally:
        LocalFileStorage._close(rcs, "test.md")
    _blank_the_author_and_date(srcs_path, "1.0")

    with pytest.raises(StorageCorruptionError):
        storage.get_history("test.md")


def test_get_history_with_limit_still_catches_corruption_older_than_the_window(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-34 audit finding:
    get_history() used to call `rcs.log(limit=limit)` and run its
    corruption checks only over that already-truncated result --
    `rcs.log(limit=N)` walks the reverse-delta chain newest-first and
    stops EARLY once it has N entries, so any corruption OLDER than the
    requested window was never even read into `entries`, let alone
    checked. get_version()/diff_versions() deliberately always scan the
    FULL chain regardless of which version was asked for (the
    established "once any corrupted entry is found anywhere in the log,
    the entire history is treated as untrustworthy" policy) -- this was
    the one sibling method whose own `limit` parameter never got the
    same treatment, so `GET /pages/{path}/history?limit=N` could return
    a clean 200 with a partial history for a page every OTHER read on
    already correctly 500s for."""
    storage.write_page("test.md", "Hello world, benign content.\n", author="alice", message="v1")

    srcs_path = storage.root / ".srcs" / "test.md.srcs"
    rcs = SimpleRCS(str(srcs_path))
    try:
        rcs.commit("v2, totally unrelated content\n", author="alice", log="v2")
    finally:
        LocalFileStorage._close(rcs, "test.md")

    # Several more healthy commits on top -- pushes the corrupted entry
    # outside a small `limit` window.
    for i in range(5):
        rcs = SimpleRCS(str(srcs_path))
        try:
            rcs.commit(f"healthy content {i}\n", author="alice", log=f"v{i + 3}")
        finally:
            LocalFileStorage._close(rcs, "test.md")
    _blank_the_author_and_date(srcs_path, "1.0")

    with pytest.raises(StorageCorruptionError):
        storage.get_history("test.md")  # unlimited -- already correctly raises
    with pytest.raises(StorageCorruptionError):
        storage.get_history("test.md", limit=2)  # must ALSO raise, not silently succeed


def test_get_history_of_ordinary_history_is_unaffected_by_the_corruption_check(
    storage: LocalFileStorage,
) -> None:
    """Regression guard: the fix above must not false-positive on ordinary,
    uncorrupted history -- including a soft-deleted page's tombstone
    entry (blank content by design, but real author/date/message)."""
    storage.write_page("normal.md", "v1\n", author="alice", message="first")
    storage.write_page("normal.md", "v2\n", author="alice", message="second")
    storage.delete_page("normal.md", author="alice")

    history = storage.get_history("normal.md")
    assert len(history) == 3
    assert history[0].message == "[deleted]"
    assert history[0].author == "alice"


def test_get_history_with_limit_still_returns_the_correct_slice_on_healthy_history(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: `limit` must still behave
    exactly as before (the N most recent entries, newest-first) on
    ordinary, uncorrupted history -- the fix only changes WHERE the
    corruption scan runs, not the returned slice itself."""
    storage.write_page("normal.md", "v1\n", author="alice", message="first")
    storage.write_page("normal.md", "v2\n", author="alice", message="second")
    storage.write_page("normal.md", "v3\n", author="alice", message="third")

    full = storage.get_history("normal.md")
    limited = storage.get_history("normal.md", limit=2)
    assert len(limited) == 2
    assert limited == full[:2]


def test_list_page_paths_per_entry_is_file_permission_error_raises_storage_access_error(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed minor round-18 audit finding:
    list_page_paths()'s per-entry directory-collision filter called
    md_path.is_file() unguarded, unlike every other .is_file()/.exists()
    call site in this class -- a PermissionError there (a TOCTOU race:
    a containing directory's access changes between rglob() yielding a
    path and this line's stat call, the same class of scenario this
    module's own docstring treats as real) used to crash the WHOLE wiki's
    listing with an unmapped exception instead of a typed
    StorageAccessError."""
    storage.write_page("a.md", "content\n", author="alice")

    real_mode = local_storage._mode

    def flaky_mode(path: Path, **kwargs: bool) -> int:
        if path.name == "a.md":
            raise PermissionError("simulated TOCTOU permission error")
        return real_mode(path, **kwargs)

    monkeypatch.setattr(local_storage, "_mode", flaky_mode)
    with pytest.raises(StorageAccessError):
        storage.list_page_paths()


def test_a_page_that_cannot_be_looked_at_is_not_a_missing_page(storage: LocalFileStorage) -> None:
    """`Path.is_file()` answers `False` for one since Python 3.14. Taken for
    "missing", a delete and a create both wrote to the history of a page whose
    file they never touched."""
    storage.write_page("sub/a.md", "x\n", author="alice")
    history = storage.root / ".srcs" / "sub" / "a.md.srcs"
    before = history.read_bytes()
    (storage.root / "sub").chmod(0o444)  # its names can be read, its files cannot
    try:
        for call in (
            lambda: storage.delete_page("sub/a.md", author="bob"),
            lambda: storage.write_page("sub/a.md", "y\n", author="bob", if_none_match="*"),
            storage.list_page_paths,
        ):
            with pytest.raises(StorageAccessError):
                call()
    finally:
        (storage.root / "sub").chmod(0o755)
    assert history.read_bytes() == before


@pytest.mark.parametrize("path", ["sub/a.md", "sub/new.md", "sub/deeper/new.md"])
def test_a_folder_that_takes_no_writes_leaves_the_history_alone(storage: LocalFileStorage, path: str) -> None:
    """The history is written first and cannot be undone, so a write or a delete
    that is bound to fail at the page's file has to fail before it."""
    storage.write_page("sub/a.md", "x\n", author="alice")
    (storage.root / "sub").chmod(0o555)  # noqa: S103
    try:
        with pytest.raises(InvalidPagePathError):
            storage.write_page(path, "y\n", author="bob")
        with pytest.raises(InvalidPagePathError if path == "sub/a.md" else PageNotFoundError):
            storage.delete_page(path, author="bob")
    finally:
        (storage.root / "sub").chmod(0o755)  # noqa: S103
    assert storage.list_history_paths() == ["sub/a.md"]
    assert [entry.author for entry in storage.get_history("sub/a.md")] == ["alice"]


def test_a_link_to_a_folder_is_neither_a_page_nor_entered(storage: LocalFileStorage) -> None:
    storage.write_page("sub/a.md", "x\n", author="alice")
    (storage.root / "linked.md").symlink_to(storage.root / "sub", target_is_directory=True)
    (storage.root / "linked").symlink_to(storage.root / "sub", target_is_directory=True)
    assert storage.list_page_paths() == storage.list_history_paths() == ["sub/a.md"]


# -- regression tests for round-19 audit findings ------------------------


def _blank_the_author_and_date(srcs_path: Path, version: str) -> None:
    """Edits one block of a `.srcs` into the corruption signature the storage
    guards look for: an entry with neither an author nor a date."""
    raw = srcs_path.read_text(encoding="utf-8")
    start = raw.index(f"ver @{version}@;")
    head, block = raw[:start], raw[start:]
    damaged = re.sub(r"^(date|author) @.*@;$", r"\1 @@;", block, count=2, flags=re.MULTILINE)
    assert damaged != block, "corruption target not found -- SimpleRCS's on-disk format changed"
    srcs_path.write_text(head + damaged, encoding="utf-8")


def _poison_the_history_out_of_band(storage: LocalFileStorage, rel_path: str) -> None:
    """Gives `rel_path` a HEAD entry with a blank author AND date.

    simple_rcs before 0.2.0 produced this state by itself from ordinary text
    ("whoever @admin"). The version in use does not, so the damage is written
    into the file. Such histories still exist -- restored from a backup,
    migrated from elsewhere, or written by an older build -- and the READ and
    WRITE paths must refuse to build on one.
    """
    srcs_path = storage._history_fs_path(rel_path)
    rcs = SimpleRCS(str(srcs_path))
    try:
        rcs.commit("second content\n", author="bob", log="second")
    finally:
        LocalFileStorage._close(rcs, rel_path)
    _blank_the_author_and_date(srcs_path, "1.1")


def test_write_page_does_not_trust_a_corrupted_head_peek_for_if_match(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-19 audit finding:
    write_page()'s own pre-commit HEAD peek (`rcs.log(limit=1)`) trusted
    a corrupted phantom history entry -- causing a client's entirely
    accurate If-Match to be wrongly rejected with a 412 reporting the
    phantom's blank current_version.

    Round 19 reached that state through write_page() itself, which could
    durably corrupt the .srcs file even while correctly rejecting the
    request (checkout()'s corruption is only detected AFTER commit() has
    written it, and there is no undo). Round 56 closed that door -- see
    `_poison_the_history_out_of_band()` for why the corruption is now
    injected from outside, and why this property still matters."""
    storage.write_page("a.md", "hello world\n", author="alice", message="initial")
    _poison_the_history_out_of_band(storage, "a.md")

    # An entirely accurate If-Match (the real "1.0" the live content is
    # still actually at) must NOT be rejected with a false 412 -- it
    # must instead surface the real problem (StorageCorruptionError),
    # not silently trust the phantom entry.
    with pytest.raises(StorageCorruptionError):
        storage.write_page("a.md", "third\n", author="carol", message="fix", if_match='"1.0"')


def test_write_page_does_not_silently_collide_versions_after_a_corrupted_write(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: a PLAIN write (no If-Match)
    onto a poisoned HEAD must also refuse to build on top of it, rather
    than silently committing a new version that collides with an
    unrelated earlier commit."""
    storage.write_page("a.md", "hello world\n", author="alice", message="initial")
    _poison_the_history_out_of_band(storage, "a.md")

    with pytest.raises(StorageCorruptionError):
        storage.write_page("a.md", "third plain\n", author="carol", message="fix2")

    # get_version() must not silently serve WRONG content for the
    # earlier, seemingly-untouched v1.0 either -- SimpleRCS's own
    # reverse-delta reconstruction means the corrupted v1.1 commit can
    # taint checkout() of v1.0 too, even though v1.0's own metadata
    # looks completely intact (found auditing this while writing this
    # very regression test -- see _log_has_corrupted_entry's docstring).
    with pytest.raises(StorageCorruptionError):
        storage.get_version("a.md", "1.0")


def test_diff_versions_of_two_uncorrupted_looking_versions_still_detects_a_tainted_chain(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-19 audit finding
    (found while writing this test suite, not by the round-19 fan-out
    itself): get_version()/diff_versions() only inspected the metadata
    of the SPECIFIC version(s) requested, on the assumption that a
    corrupted entry elsewhere in a page's history couldn't affect a
    request for a different, seemingly-untouched version -- but
    SimpleRCS reconstructs any version via reverse deltas from HEAD, so
    ONE corrupted delta can silently taint reconstruction of an older
    version too, even though that older version's own metadata (author,
    date) looks completely intact. See _log_has_corrupted_entry's
    docstring in storage/local.py."""
    storage.write_page("a.md", "hello world\n", author="alice", message="initial")
    _poison_the_history_out_of_band(storage, "a.md")

    # Neither version_a nor version_b below is the corrupted entry
    # itself (there is no valid "1.1" to even ask for -- the corrupted
    # commit's own metadata is blank) -- but the whole chain must still
    # be refused rather than silently diffing wrong/empty content.
    with pytest.raises(StorageCorruptionError):
        storage.diff_versions("a.md", "1.0", "1.0")


def test_delete_page_with_stale_if_match_is_rejected(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed major round-19 audit finding:
    DELETE had no If-Match precondition support at all, unlike write_page
    -- any delete unconditionally removed the current live page
    regardless of what version the caller actually intended to delete,
    so a second editor's concurrent edit the deleting client never saw
    could be silently discarded with zero protection."""
    v1 = storage.write_page("foo.md", "v1\n", author="alice")
    storage.write_page("foo.md", "v2\n", author="bob", if_match=f'"{v1.version}"')

    with pytest.raises(PageConflictError):
        storage.delete_page("foo.md", author="carol", if_match=f'"{v1.version}"')
    assert storage.read_page("foo.md").content == "v2\n"  # untouched


def test_delete_page_with_fresh_if_match_succeeds(storage: LocalFileStorage) -> None:
    """Regression guard for the fix above: a client with an accurate,
    current If-Match must still be able to delete normally."""
    written = storage.write_page("foo.md", "v1\n", author="alice")
    storage.delete_page("foo.md", author="alice", if_match=f'"{written.version}"')
    assert not storage.page_exists("foo.md")


def test_delete_page_if_match_wildcard_still_works(storage: LocalFileStorage) -> None:
    """Regression guard: `If-Match: *` (matches any current
    representation) must still succeed for an existing page, the same
    semantics write_page() already gives it."""
    storage.write_page("foo.md", "v1\n", author="alice")
    storage.delete_page("foo.md", author="alice", if_match="*")
    assert not storage.page_exists("foo.md")


def test_delete_page_if_match_against_a_live_no_history_page(
    storage: LocalFileStorage,
) -> None:
    """Regression guard: a page with a live .md file but no .srcs history
    yet (directly placed on disk) reports version "" -- If-Match against
    that exact echoed value (or the wildcard) must still succeed, mirroring
    write_page()'s own identical "live file, no history" precondition
    handling."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "dropped.md").write_text("direct content\n")
    assert storage.read_page("dropped.md").version == ""

    storage.delete_page("dropped.md", author="alice", if_match='""')
    assert not storage.page_exists("dropped.md")


def test_delete_page_without_if_match_is_unconditional_as_before(
    storage: LocalFileStorage,
) -> None:
    """Regression guard: the fix above must not change behavior for the
    overwhelmingly common case -- a DELETE with no If-Match header at all
    (if_match=None) still deletes unconditionally, exactly as before this
    round."""
    storage.write_page("foo.md", "v1\n", author="alice")
    storage.delete_page("foo.md", author="alice")
    assert not storage.page_exists("foo.md")


def test_write_page_content_that_triggers_simplercs_head_detection_bug_raises_storage_corruption(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed round-6 audit finding: SimpleRCS
    locates its own HEAD block by scanning the raw .srcs bytes for the
    literal marker "ver @", but '@' is escaped to '@@' in stored content,
    so ordinary text containing a word ending in "...ver" immediately
    followed by an "@mention" (e.g. "whoever @admin") makes that scanner
    false-positive-match *inside the content field itself*. Before this
    fix, write_page() blindly trusted the resulting checkout()/log()
    round-trip, silently writing the live .md file empty and returning
    corrupted metadata (author/date/message as None) instead of the real
    content -- and the None fields then crashed PageRead's pydantic
    validation with an unmapped 500 at the HTTP layer. Verified this is a
    real, non-adversarial phrase, not a contrived one -- 'moreover @alice',
    'whatever @bob mentioned', and 'changelog: version @2 notes' all
    trigger it too."""
    with pytest.raises(StorageCorruptionError):
        storage.write_page(
            "oncall.md",
            "Reach out to whoever @admin is on call this week.\n",
            author="alice",
            message="initial",
        )
    # The live .md file must NOT have been created with corrupted content --
    # only the underlying .srcs commit (which this fix can't roll back, see
    # write_page's own comment) is affected.
    assert not storage.page_exists("oncall.md")


def test_write_page_with_ordinary_at_mention_content_is_unaffected(storage: LocalFileStorage) -> None:
    """Regression guard for the fix above: content containing an ordinary
    '@mention' NOT immediately preceded by a "...ver"-ending word must
    still save correctly -- this fix must not be overly broad."""
    written = storage.write_page("team.md", "Reach out to @admin for help.\n", author="alice")
    assert written.content == "Reach out to @admin for help.\n"


def test_get_version_of_corrupted_delta_raises_storage_corruption(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed round-6 audit finding: SimpleRCS
    itself raises SimpleRCSCorruptionError for a genuinely corrupted delta
    chain (distinct from write_page's own defensive round-trip check above,
    which catches a *silent* false positive with no exception at all --
    this is SimpleRCS already telling us something's wrong). This was
    previously uncaught anywhere in get_version()/get_history()/
    diff_versions(), surfacing as a raw, unmapped 500 instead of this
    API's usual {"detail": ...} error shape."""
    storage.write_page("a.md", "v1\n", author="alice")
    storage.write_page("a.md", "v1\nv2\n", author="alice")
    storage.write_page("a.md", "v1\nv2\nv3\n", author="alice")

    history_path = tmp_path / "wiki" / ".srcs" / "a.md.srcs"
    content = history_path.read_text()
    corrupted = content.replace("delta @d3 1\n@;", "delta @d3 abc\n@;")
    assert corrupted != content, "corruption target string not found -- SimpleRCS's on-disk format changed"
    history_path.write_text(corrupted)

    with pytest.raises(StorageCorruptionError):
        storage.get_version("a.md", "1.0")
    with pytest.raises(StorageCorruptionError):
        storage.diff_versions("a.md", "1.0", "1.2")


def test_delete_page_of_corrupted_history_raises_storage_corruption(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed round-7 audit finding: delete_page()
    was the one write path in this file that never caught
    SimpleRCSCorruptionError -- write_page/get_history/get_version/
    diff_versions all already guard against it (round 6's fix). A
    corrupted .srcs history file turned DELETE /pages/{path} into an
    unmapped 500 instead of this API's usual StorageCorruptionError."""
    storage.write_page("a.md", "v1\n", author="alice")

    history_path = tmp_path / "wiki" / ".srcs" / "a.md.srcs"
    content = history_path.read_text()
    corrupted = content.replace("ver @1.0@;", "ver @X.Y@;")  # malformed version string
    assert corrupted != content, "corruption target string not found -- SimpleRCS's on-disk format changed"
    history_path.write_text(corrupted)

    with pytest.raises(StorageCorruptionError):
        storage.delete_page("a.md", author="alice")


def test_list_pages_survives_corrupted_head_metadata_with_none_fields(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed round-7 audit finding: list_pages()
    (and get_recent_changes(), which calls it) read HEAD metadata with the
    unfixed `meta.get(key, default)` pattern -- unlike every sibling method
    (read_page/write_page/get_history/get_version), which round 6 already
    hardened with `meta.get(key) or default` specifically because
    SimpleRCS's HEAD-detection corruption bug can return a metadata dict
    with these keys *present but explicitly None*, not just missing --
    `.get(key, default)` only falls back for a *missing* key, so this
    crashed PageSummary's non-Optional str validation for the whole
    listing over one corrupted page. Simulates the exact shape SimpleRCS's
    log() legitimately returns in that scenario -- this is the documented
    bug's real output shape, not an exotic hypothetical (see write_page's
    own comment on it)."""
    storage.write_page("a.md", "content\n", author="alice")
    monkeypatch.setattr(
        LocalFileStorage,
        "_head_meta",
        lambda self, history_path: {"ver": None, "author": None, "date": None, "log": None},
    )

    pages = storage.list_pages()

    assert len(pages) == 1
    assert pages[0].version == ""
    assert pages[0].author == ""
    assert pages[0].date == ""
    assert pages[0].message == ""


def test_page_exists_raises_storage_access_error_on_permission_denied(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed round-10 audit finding: round 9
    fixed the identical PermissionError-from-.exists() gap in
    routers/assets.py's asset-serving route, but the core page storage
    methods (page_exists, read_page, write_page, delete_page, get_history,
    get_version, diff_versions) still called .exists() unguarded --
    Path.exists()/is_file() only swallow OSErrors shaped like "doesn't
    exist" and re-raise everything else, including PermissionError from a
    containing directory with restrictive permissions (a realistic
    scenario this module's own docstring calls out: a Dropbox/JuiceFS-
    synced or admin-locked-down subtree)."""
    locked = tmp_path / "wiki" / "locked"
    locked.mkdir(parents=True, exist_ok=True)
    (locked / "page.md").write_text("secret\n")
    os.chmod(locked, 0o000)
    try:
        with pytest.raises(StorageAccessError):
            storage.page_exists("locked/page.md")
        with pytest.raises(StorageAccessError):
            storage.read_page("locked/page.md")
    finally:
        # Restore permissions before pytest's own tmp_path cleanup runs.
        os.chmod(locked, 0o755)  # noqa: S103 -- test-only cleanup, not production file permissions


def test_write_page_raises_storage_access_error_on_permission_denied(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    locked = tmp_path / "wiki" / "locked"
    locked.mkdir(parents=True, exist_ok=True)
    os.chmod(locked, 0o000)
    try:
        with pytest.raises(StorageAccessError):
            storage.write_page("locked/page.md", "content\n", author="alice")
    finally:
        os.chmod(locked, 0o755)  # noqa: S103


# -- regression tests for round-20 audit findings -------------------------


def test_list_pages_does_not_return_a_ghost_entry_for_a_concurrently_deleted_page(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed major round-20 audit finding:
    list_pages() takes an unlocked snapshot via list_page_paths(), then
    for each path acquires a SEPARATE _lock_for(rel_path) only around the
    _head_meta() call -- which only ever checks the .srcs HISTORY file,
    never the live .md page. delete_page() is a soft delete: it commits a
    real "[deleted]" tombstone to that same .srcs history and only
    afterward unlinks the live file, all under its own single lock
    acquisition. If that whole delete_page() call runs to completion in
    the window between list_pages()'s snapshot and its own later lock
    acquisition for the same path, _head_meta() happily returns the
    tombstone's real-looking metadata for a page whose live file is
    already gone -- silently listing a "ghost" entry inconsistent with
    page_exists()/read_page() for the identical path at the identical
    moment."""
    storage.write_page("race.md", "v1\n", author="alice")

    real_list_page_paths = LocalFileStorage.list_page_paths

    def list_page_paths_then_race_a_delete(self):
        paths = real_list_page_paths(self)
        # Simulates delete_page() running to completion, through the REAL
        # per-page lock, in the exact window this finding describes --
        # forced deterministically rather than timing-dependent.
        self.delete_page("race.md", author="bob")
        return paths

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", list_page_paths_then_race_a_delete)

    pages = storage.list_pages()

    assert pages == [], "a page deleted before its own metadata was read must not be listed at all"
    assert not storage.page_exists("race.md")


def test_get_recent_changes_does_not_return_a_ghost_entry_for_a_concurrently_deleted_page(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard for the fix above: get_recent_changes() is built
    directly on top of list_pages(), so it must inherit the same fix."""
    storage.write_page("race.md", "v1\n", author="alice")

    real_list_page_paths = LocalFileStorage.list_page_paths

    def list_page_paths_then_race_a_delete(self):
        paths = real_list_page_paths(self)
        self.delete_page("race.md", author="bob")
        return paths

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", list_page_paths_then_race_a_delete)

    assert storage.get_recent_changes() == []


def test_head_meta_and_related_reads_raise_storage_access_error_not_bare_oserror_on_permission_denied_history(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed CRITICAL round-20 audit finding:
    `rcs = SimpleRCS(str(history_path))` -- the constructor itself does
    real file I/O and can raise a bare OSError -- sat OUTSIDE the
    try/except OSError block in _head_meta()/get_history()/get_version()/
    diff_versions(), so a permission-denied (or TOCTOU-removed) history
    file crashed these with an unmapped, non-JSON 500 instead of the
    typed StorageAccessError every sibling failure mode already gets.
    _head_meta() backs list_pages()/read_page(), so this could crash the
    ENTIRE wiki listing over ONE page's history file having a permission
    problem -- worse than a single-page failure."""
    storage.write_page("test.md", "hello world\n", author="alice", message="init")
    history_path = storage._history_fs_path("test.md")
    os.chmod(history_path, 0o000)
    try:
        with pytest.raises(StorageAccessError):
            storage.get_history("test.md")
        with pytest.raises(StorageAccessError):
            storage.get_version("test.md", "1.0")
        with pytest.raises(StorageAccessError):
            storage.diff_versions("test.md", "1.0", "1.0")
        # _head_meta()'s own philosophy is "degrade, don't raise" (it only
        # ever supplements an otherwise-fine page read/listing) -- these
        # must NOT raise at all, just come back with unknown metadata.
        assert storage.list_pages() == [
            PageInfo(path="test.md", version="", author="", date="", message=""),
        ]
        page = storage.read_page("test.md")
        assert page.content == "hello world\n"
        assert page.version == ""
    finally:
        os.chmod(history_path, 0o755)  # noqa: S103


def test_get_history_of_a_live_page_with_no_srcs_history_yet_is_empty_not_404(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed round-20 audit finding: get_history()
    gated its response purely on whether the .srcs history file exists,
    404ing "Page not found" whenever it didn't -- with no check of whether
    the LIVE .md file exists. But a page placed directly on disk (no
    .srcs yet -- this module's own docstring treats this as a normal,
    first-class state) correctly 200s from read_page()/GET /pages/{path},
    and is correctly listed by GET /pages -- so GET /pages/{path}/history
    404ing for the exact same path at the exact same moment was a genuine
    cross-endpoint inconsistency. The correct response for "page exists
    but has no commit history yet" is an EMPTY list, not a 404."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "direct.md").write_text("hello world, placed directly on disk\n")

    assert storage.get_history("direct.md") == []
    assert storage.page_exists("direct.md")


def test_get_history_of_a_truly_missing_page_still_404s(storage: LocalFileStorage) -> None:
    """Regression guard for the fix above: the fix must not turn EVERY
    get_history() 404 into an empty list -- a page that doesn't exist at
    all (no live file, no history) must still raise PageNotFoundError."""
    with pytest.raises(PageNotFoundError):
        storage.get_history("truly-missing.md")


# -- regression tests for round-21 audit findings -------------------------


def test_internal_symlink_alias_is_canonicalized_not_listed_as_a_second_page(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed CRITICAL round-21 audit finding: an
    ordinary, non-escaping internal symlink (both endpoints inside root --
    this module's own docstring elsewhere explicitly treats this as a
    normal, expected scenario, "an ordinary artifact of many sync tools,
    shared-notes setups, or an admin linking in a shared doc") used to be
    listed as a SECOND, independent page, and _normalize_rel_path() used
    to return the literal alias string unchanged -- so _lock_for()'s
    lock-table key, the .srcs history location, and the live-file location
    all silently diverged between the two names for the exact same
    physical file."""
    storage.write_page("notes/foo.md", "original content\n", author="alice")
    os.symlink(storage.root / "notes" / "foo.md", storage.root / "mirror.md")

    assert storage.list_page_paths() == ["notes/foo.md"]

    # Writing through the alias must transparently operate on the real,
    # canonical page -- not silently fork into an independent second page.
    written = storage.write_page("mirror.md", "written via alias\n", author="bob")
    assert written.path == "notes/foo.md"
    assert (storage.root / "notes" / "foo.md").read_text() == "written via alias\n"
    assert (storage.root / "mirror.md").is_symlink()  # untouched, not replaced by a regular file


def test_dangling_internal_symlink_is_rejected_not_silently_redirected(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-36 audit finding:
    round 21's alias-canonicalization fix (see the test above) only ever
    considered a symlink whose TARGET ALREADY EXISTS -- Path.resolve()
    still fully resolves a DANGLING symlink's lexical target even though
    nothing exists there, so a pre-existing dangling symlink used to
    silently redirect a brand-new page's write/read/delete to the
    symlink's own target path -- a path the client never named -- while
    the literal requested path stayed dangling forever, with zero error
    or log anywhere."""
    storage.root.mkdir(parents=True, exist_ok=True)
    os.symlink(storage.root / "missing-target.md", storage.root / "newpage.md")

    with pytest.raises(InvalidPagePathError):
        storage.write_page("newpage.md", "Hello World\n", author="tester")

    # Nothing should have been silently committed under the symlink's
    # own (unintended) target path either.
    assert not (storage.root / "missing-target.md").exists()


def test_dangling_internal_symlink_in_an_ancestor_component_is_also_rejected(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the identical redirection
    hazard applies when the dangling symlink is a MIDDLE path component,
    not just the leaf -- Path.resolve() follows a dangling symlink's
    lexical target and appends any remaining segments regardless of
    where in the path it sits."""
    storage.root.mkdir(parents=True, exist_ok=True)
    os.symlink(storage.root / "missing-dir", storage.root / "brokenlink")

    with pytest.raises(InvalidPagePathError):
        storage.write_page("brokenlink/page.md", "hi\n", author="tester")


def test_internal_symlink_alias_concurrent_writes_are_serialized_not_corrupted(
    storage: LocalFileStorage,
) -> None:
    """Regression test for the same round-21 finding's core demonstrated
    harm: two threads writing concurrently, one via each alias name, used
    to run under two INDEPENDENT locks (zero mutual exclusion) and both
    "succeed", each permanently and silently diverging from the other's
    version of "the same page" with no error, no StorageCorruptionError,
    no conflict at all."""
    storage.write_page("notes/foo.md", "original content\n", author="alice")
    os.symlink(storage.root / "notes" / "foo.md", storage.root / "mirror.md")

    results = {}
    barrier = threading.Barrier(2)

    def writer(path: str, content: str, key: str) -> None:
        barrier.wait()
        results[key] = storage.write_page(path, content, author=key)

    t1 = threading.Thread(target=writer, args=("notes/foo.md", "content-from-notes\n" * 500, "A"))
    t2 = threading.Thread(target=writer, args=("mirror.md", "content-from-mirror\n" * 500, "B"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Both must resolve to the SAME canonical page/history -- sequential,
    # non-colliding versions (proving the writes were actually serialized
    # by a shared lock), not two independent "1.1"s.
    assert {results["A"].path, results["B"].path} == {"notes/foo.md"}
    assert {results["A"].version, results["B"].version} == {"1.1", "1.2"}

    live = (storage.root / "notes" / "foo.md").read_text()
    for key in ("A", "B"):
        content = storage.get_version("notes/foo.md", results[key].version).content
        expected_prefix = "content-from-notes" if key == "A" else "content-from-mirror"
        assert content.startswith(expected_prefix), f"{key}'s own committed version was corrupted/swapped"
    head_key = "A" if results["A"].version > results["B"].version else "B"
    assert storage.get_version("notes/foo.md", results[head_key].version).content == live


def test_symlink_escaping_root_is_still_rejected_after_the_internal_alias_fix(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression guard for the fix above: the pre-existing round-14
    protection against a symlink resolving OUTSIDE WIKI_ROOT must still
    work -- the internal-alias canonicalization only applies to symlinks
    that stay inside root."""
    outside = tmp_path / "outside.md"
    outside.write_text("secret\n")
    storage.root.mkdir(parents=True, exist_ok=True)
    os.symlink(outside, storage.root / "escape.md")

    with pytest.raises(InvalidPagePathError):
        storage._normalize_rel_path("escape.md")
    assert storage.list_page_paths() == []


# -- regression tests for round-28 audit findings -------------------------


def test_symlink_resolving_into_the_reserved_history_directory_is_rejected(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed CRITICAL round-28 audit finding:
    round 21's alias-canonicalization fix above (see
    test_internal_symlink_alias_is_canonicalized_not_listed_as_a_second_page)
    made _normalize_rel_path() return the RESOLVED identity instead of the
    literal client-supplied string -- but never re-ran the dot-segment/
    reserved-namespace check (the one that rejects e.g. "../.srcs/x.md"
    supplied literally) against that resolved identity. A symlink whose
    target resolves INTO the reserved history directory -- e.g.
    `root/shortcut.md -> root/.srcs/other.md.srcs` -- silently returned
    '.srcs/other.md.srcs' as the "canonical" rel_path: a string that would
    have been rejected outright had the client supplied it literally.
    Every single-page operation built on this return value then operated
    on `other.md`'s REAL, raw SimpleRCS history file: read_page('shortcut.md')
    disclosed other.md's entire raw delta-log (every historical version's
    full content, author, date, and commit message) verbatim as if it were
    shortcut.md's own content, and write_page('shortcut.md', ...) took a
    completely different lock than other.md's real lock, bypassing this
    class's own per-page mutual-exclusion guarantee for the victim page."""
    storage.write_page("other.md", "secret original content v1\n", author="alice", message="init")
    os.symlink(storage.root / storage.history_dirname / "other.md.srcs", storage.root / "shortcut.md")

    with pytest.raises(InvalidPagePathError):
        storage._normalize_rel_path("shortcut.md")

    # The actual, demonstrated impact -- read_page() must not leak other.md's
    # raw history through the alias.
    with pytest.raises(InvalidPagePathError):
        storage.read_page("shortcut.md")
    with pytest.raises(InvalidPagePathError):
        storage.write_page("shortcut.md", "attacker-controlled content\n", author="mallory")

    # other.md itself must remain completely untouched by the rejected attempt.
    assert storage.read_page("other.md").content == "secret original content v1\n"


def test_symlink_resolving_into_a_nested_reserved_segment_is_also_rejected(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the reserved-namespace check
    must apply to EVERY segment of the resolved path, not just a leading
    one -- a symlink landing inside a dot-prefixed segment nested deeper
    than the top level must be rejected the identical way."""
    (storage.root / "notes").mkdir(parents=True, exist_ok=True)
    (storage.root / "notes" / ".hidden").mkdir()
    (storage.root / "notes" / ".hidden" / "real.md").write_text("nested secret\n")
    os.symlink(storage.root / "notes" / ".hidden" / "real.md", storage.root / "alias.md")

    with pytest.raises(InvalidPagePathError):
        storage._normalize_rel_path("alias.md")


def test_legitimate_internal_symlink_alias_to_an_ordinary_page_still_works(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the round-21 fix this closes a
    gap in must remain fully functional for its own original, legitimate
    case -- a symlink between two ORDINARY pages (neither endpoint inside
    the reserved history namespace) must still canonicalize correctly, not
    be swept up by the new, stricter check."""
    storage.write_page("notes/foo.md", "hello\n", author="alice")
    os.symlink(storage.root / "notes" / "foo.md", storage.root / "mirror.md")

    assert storage._normalize_rel_path("mirror.md") == "notes/foo.md"
    assert storage.read_page("mirror.md").content == "hello\n"


def test_get_version_and_diff_versions_map_malformed_delta_block_to_storage_corruption(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-21 audit finding:
    SimpleRCS.checkout()/diff() can raise a bare KeyError('text') (or a
    sibling ValueError) instead of their own typed SimpleRCSCorruptionError
    when a NON-HEAD .srcs block's ver/date/author/log header parses
    cleanly (so it looks completely normal to both this class's own
    duplicate-version/blank-metadata checks, to _log_has_corrupted_entry's
    whole-chain scan, AND to get_history(), which never touches content at
    all) but its delta/text VALUE is malformed. Left uncaught, this bare
    exception used to bypass the entire {"detail": ...} JSON contract
    every other failure in this class goes through."""
    storage.write_page("p.md", "v1 content\n", author="alice")
    storage.write_page("p.md", "v2 content\n", author="alice")
    storage.write_page("p.md", "v3 content\n", author="alice")

    srcs_path = storage.root / ".srcs" / "p.md.srcs"
    raw = srcs_path.read_text()
    # Corrupts the v1.1 (non-HEAD) block's delta value by removing its
    # closing unescaped '@' before the next block's marker -- the exact
    # malformed-block shape simple_rcs.py's own commit() comment
    # documents guarding against with .get(), but checkout()/diff() don't.
    marker = "delta @d1 1\na1 1\nv2 content\n@;"
    assert marker in raw
    srcs_path.write_text(raw.replace(marker, "delta @d1 1\na1 1\nv2 content\nX;"))

    # get_history() sees nothing wrong -- the corruption is scoped to
    # content reconstruction, not any metadata get_history() itself reads.
    history = storage.get_history("p.md")
    assert len(history) == 3
    assert all(e.author == "alice" for e in history)

    with pytest.raises(StorageCorruptionError):
        storage.get_version("p.md", "1.0")
    with pytest.raises(StorageCorruptionError):
        storage.get_version("p.md", "1.1")
    with pytest.raises(StorageCorruptionError):
        storage.diff_versions("p.md", "1.0", "1.2")

    # The HEAD version (stored as full text, not a delta reconstruction)
    # is unaffected -- the corruption is scoped to older-version reads.
    assert storage.get_version("p.md", "1.2").content == "v3 content\n"
    assert storage.read_page("p.md").content == "v3 content\n"


def test_delete_page_with_stale_if_match_against_a_never_existed_page_is_412_not_404(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-21 audit finding:
    delete_page() raised PageNotFoundError as its very first check, before
    if_match was ever examined -- so a DELETE with an If-Match header
    against a page that has never existed always 404'd no matter what the
    header said, instead of the 412 RFC 7232 requires (write_page()'s own
    identical precondition gate gets this right: a genuinely nonexistent
    page's current_version is None, and None can never satisfy any
    If-Match value, including "*")."""
    with pytest.raises(PageConflictError):
        storage.delete_page("ghost.md", author="alice", if_match='"1.0"')
    with pytest.raises(PageConflictError):
        storage.delete_page("ghost2.md", author="alice", if_match="*")


def test_delete_page_with_if_match_against_a_soft_deleted_page_is_412_not_404(
    storage: LocalFileStorage,
) -> None:
    """Regression test for the same round-21 finding's soft-deleted-page
    case: a page whose live .md file is gone (delete_page()'s own
    tombstone commit still in history) must ALSO 412 on any If-Match, not
    404 -- matching write_page()'s own already-correct handling of the
    identical resource state (round 10's `test_if_match_wildcard_
    rejects_a_soft_deleted_page`)."""
    storage.write_page("hello.md", "v1\n", author="alice")
    storage.delete_page("hello.md", author="alice")

    with pytest.raises(PageConflictError):
        storage.delete_page("hello.md", author="alice", if_match="*")

    # Unconditional (no If-Match at all) must remain unchanged: still 404,
    # not 412 -- there's genuinely nothing to apply a "condition" to.
    with pytest.raises(PageNotFoundError):
        storage.delete_page("hello.md", author="alice")


# -- regression tests for round-22 audit findings -------------------------


def test_write_page_does_not_leak_a_temp_file_when_the_final_rename_fails(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-22 audit finding:
    _atomic_write()'s `tmp_path.write_text(...)` durably writes the temp
    file to disk BEFORE the final `tmp_path.replace(path)` can fail --
    left uncleaned on that failure, the orphaned `<name>.tmp-<uuid>` file
    (real content and all) stayed on disk forever: invisible to the app
    (its name doesn't end in `.md`, so list_page_paths()'s `rglob("*.md")`
    never surfaces it), and every retry of a write that keeps failing the
    same way left ANOTHER orphan behind -- unbounded disk growth from
    ordinary, non-malicious use."""
    # Makes root/foo.md a real DIRECTORY (mkdir(parents=True) side effect
    # of writing a nested page) -- so a subsequent bare "foo.md" write's
    # own _atomic_write() rename collides with it and fails.
    storage.write_page("foo.md/bar.md", "nested content", author="alice")

    with pytest.raises(InvalidPagePathError):
        storage.write_page("foo.md", "collision content", author="bob")

    leftovers = [p for p in storage.root.iterdir() if ".tmp-" in p.name]
    assert leftovers == [], f"orphaned temp file(s) left behind: {leftovers}"


# -- regression tests for round-23 audit findings -------------------------


def _write_malformed_hash_algo_srcs(storage: LocalFileStorage, rel_path: str) -> None:
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / rel_path).write_text("hello world\n", encoding="utf-8")
    history_path = storage._history_fs_path(rel_path)
    history_path.parent.mkdir(parents=True, exist_ok=True)
    history_path.write_bytes(
        b"# SimpleRCS v2.0; hash_algo=bogus_not_a_real_algo; encoding=utf-8;\n"
        b"ver @1.0@; date @2024-01-01@; author @alice@; log @init@; text @hello@;\n"
    )


def test_read_page_and_list_pages_degrade_gracefully_on_simplercs_value_error(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed CRITICAL round-23 audit finding:
    SimpleRCS's own constructor does real v2-header parsing and raises a
    bare ValueError (not SimpleRCSCorruptionError, not OSError) for a
    malformed header it can't make sense of -- e.g. an unrecognized
    `hash_algo=` value. Nothing in this class caught it: _head_meta()
    (backing BOTH read_page() and list_pages()/get_recent_changes() -- the
    WHOLE wiki listing) propagated it unmapped, so one page with this
    malformed header used to crash the entire listing, not just itself."""
    _write_malformed_hash_algo_srcs(storage, "foo.md")

    # _head_meta()'s own philosophy is "degrade, don't raise" -- must NOT
    # raise at all, just come back with unknown metadata.
    page = storage.read_page("foo.md")
    assert page.content == "hello world\n"
    assert page.version == ""
    assert storage.list_pages() == [PageInfo(path="foo.md", version="", author="", date="", message="")]


def test_get_history_write_page_delete_page_map_simplercs_value_error_to_storage_corruption(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: unlike _head_meta() (which
    degrades), get_history()/write_page()/delete_page() have no sensible
    "unknown" fallback -- the SAME ValueError must raise a mapped
    StorageCorruptionError for each of them instead of an unmapped 500."""
    _write_malformed_hash_algo_srcs(storage, "foo.md")

    with pytest.raises(StorageCorruptionError):
        storage.get_history("foo.md")
    with pytest.raises(StorageCorruptionError):
        storage.write_page("foo.md", "new content", author="bob")
    with pytest.raises(StorageCorruptionError):
        storage.delete_page("foo.md", author="bob")


def test_hard_linked_page_is_refused_not_silently_corrupted_on_write(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-23 audit finding: a
    POSIX hard link (two directory entries sharing one inode, no symlink
    involved) is completely invisible to `Path.resolve()`, so round 21's
    entire symlink-alias canonicalization fix doesn't apply to it -- two
    hard-linked page names would otherwise get two independent locks, two
    independently-diverging .srcs histories, and _atomic_write()'s
    rename-based replace would silently BREAK the hard link on the first
    write through either name. Refusing loudly, before anything is
    written, turns silent corruption into a safe rejection."""
    storage.write_page("notes/foo.md", "original\n", author="alice")
    (storage.root / "twin.md").hardlink_to(storage.root / "notes" / "foo.md")

    assert sorted(storage.list_page_paths()) == ["notes/foo.md", "twin.md"]

    with pytest.raises(StorageCorruptionError):
        storage.write_page("notes/foo.md", "edit via real name\n", author="alice")
    with pytest.raises(StorageCorruptionError):
        storage.write_page("twin.md", "edit via hard-linked alias\n", author="bob")

    # Untouched -- refused before any write happened.
    assert (storage.root / "notes" / "foo.md").read_text() == "original\n"
    assert (storage.root / "notes" / "foo.md").stat().st_ino == (storage.root / "twin.md").stat().st_ino


def test_hard_linked_page_is_refused_not_silently_corrupted_on_delete(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: delete_page() must refuse the
    identical hard-linked page too, not just write_page()."""
    storage.write_page("notes/foo.md", "original\n", author="alice")
    (storage.root / "twin.md").hardlink_to(storage.root / "notes" / "foo.md")

    with pytest.raises(StorageCorruptionError):
        storage.delete_page("twin.md", author="bob")

    assert (storage.root / "notes" / "foo.md").read_text() == "original\n"


def test_write_page_of_a_never_hard_linked_page_is_unaffected(storage: LocalFileStorage) -> None:
    """Regression guard: the fix above must not false-positive on an
    ordinary page that was never hard-linked at all (st_nlink == 1)."""
    storage.write_page("plain.md", "v1\n", author="alice")
    written = storage.write_page("plain.md", "v2\n", author="alice")
    assert written.content == "v2\n"


# -- regression tests for round-24 audit findings -------------------------


def test_write_page_catches_a_hard_link_created_immediately_before_the_rename(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-24 audit finding:
    round 23's _refuse_if_hard_linked() was checked once, at the very top
    of write_page(), well before the actual _atomic_write() rename -- a
    full SimpleRCS commit()/checkout()/log() round trip (real file I/O)
    sat in between, during which a hard link created by something OUTSIDE
    this class's API (an external `ln`, a backup tool, rsync
    --link-dest) was completely invisible to the check that already ran
    and passed. Moving the re-check to immediately before the rename
    itself (inside _atomic_write()) closes that window down to the
    absolute minimum this architecture allows."""
    storage.write_page("foo.md", "original\n", author="alice")
    page_path = storage._page_fs_path("foo.md")
    alias_path = storage.root / "alias.md"

    real_atomic_write = LocalFileStorage._atomic_write

    def atomic_write_then_race_a_hardlink(path, content, rel_path, **kwargs):
        os.link(page_path, alias_path)  # lands as late as this test can inject it
        real_atomic_write(path, content, rel_path, **kwargs)

    LocalFileStorage._atomic_write = staticmethod(atomic_write_then_race_a_hardlink)
    try:
        with pytest.raises(StorageCorruptionError):
            storage.write_page("foo.md", "EDITED\n", author="bob")
    finally:
        LocalFileStorage._atomic_write = staticmethod(real_atomic_write)

    assert page_path.read_text() == "original\n", "write must not have gone through once the race was detected"


def test_delete_page_catches_a_hard_link_created_during_the_tombstone_commit(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: delete_page() ALSO has an
    original, early _refuse_if_hard_linked() check (round 23, at the very
    top of the method) in addition to its round-24 re-check immediately
    before the final unlink() -- so a hard link that already existed
    before delete_page() was even called is already caught by the early
    check. The genuinely NEW case round 24 closes is a hard link that
    appears DURING the tombstone commit's own real file I/O, in the
    window between those two checks -- simulated here by injecting it as
    a side effect of the SimpleRCS commit call itself."""
    storage.write_page("foo.md", "secret\n", author="alice")
    page_path = storage._page_fs_path("foo.md")
    alias_path = storage.root / "alias.md"

    real_commit = SimpleRCS.commit

    def commit_then_race_a_hardlink(self, *args, **kwargs):
        if not alias_path.exists():
            os.link(page_path, alias_path)
        return real_commit(self, *args, **kwargs)

    SimpleRCS.commit = commit_then_race_a_hardlink
    try:
        with pytest.raises(StorageCorruptionError):
            storage.delete_page("foo.md", author="bob")
    finally:
        SimpleRCS.commit = real_commit

    assert page_path.read_text() == "secret\n", "delete must not have gone through once the race was detected"


def test_close_failure_raises_storage_access_error_not_a_bare_oserror(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-24 audit finding:
    _close()'s `rcs.stream.close()` (which internally flushes buffered
    writes) was never guarded against OSError -- a close-time failure
    (disk-full, a transient I/O error on a synced/network-mounted
    directory) bypassed every StorageAccessError mapping this class
    otherwise has, since it ran inside an unguarded `finally:`, which
    propagates past every sibling `except` clause of the same
    try/except/finally statement."""
    storage.write_page("foo.md", "hello\n", author="alice")

    class FailingCloseStream:
        def __init__(self, real):
            self._real = real
            self._raised_once = False

        def close(self):
            # Raises only the FIRST time, then no-ops -- otherwise
            # SimpleRCS's own `__del__` (which also calls `close()` as a
            # GC-time fallback) hits the identical simulated failure a
            # second time, producing a noisy but harmless
            # PytestUnraisableExceptionWarning unrelated to what this test
            # actually checks.
            if not self._raised_once:
                self._raised_once = True
                raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self._real, name)

    real_close = LocalFileStorage._close

    def close_with_failing_stream(rcs, rel_path):
        rcs.stream = FailingCloseStream(rcs.stream)
        real_close(rcs, rel_path)

    LocalFileStorage._close = staticmethod(close_with_failing_stream)
    try:
        with pytest.raises(StorageAccessError):
            storage.write_page("foo.md", "world\n", author="alice")
    finally:
        LocalFileStorage._close = staticmethod(real_close)


def test_read_page_and_list_pages_degrade_gracefully_on_close_failure(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: unlike write_page()/
    delete_page()/get_history()/get_version()/diff_versions() (which
    should raise), _head_meta() -- backing read_page()/list_pages() --
    must keep its established "always degrade to unknown metadata, never
    block an otherwise-fine read or whole-wiki listing" behavior even
    when close() itself fails."""
    storage.write_page("foo.md", "hello\n", author="alice")

    class FailingCloseStream:
        def __init__(self, real):
            self._real = real
            self._raised_once = False

        def close(self):
            # Raises only the FIRST time, then no-ops -- otherwise
            # SimpleRCS's own `__del__` (which also calls `close()` as a
            # GC-time fallback) hits the identical simulated failure a
            # second time, producing a noisy but harmless
            # PytestUnraisableExceptionWarning unrelated to what this test
            # actually checks.
            if not self._raised_once:
                self._raised_once = True
                raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self._real, name)

    real_close = LocalFileStorage._close

    def close_with_failing_stream(rcs, rel_path):
        rcs.stream = FailingCloseStream(rcs.stream)
        real_close(rcs, rel_path)

    LocalFileStorage._close = staticmethod(close_with_failing_stream)
    try:
        page = storage.read_page("foo.md")
        assert page.content == "hello\n"
        assert storage.list_pages() == [PageInfo(path="foo.md", version="", author="", date="", message="")]
    finally:
        LocalFileStorage._close = staticmethod(real_close)


# -- regression tests for round-25 audit findings -------------------------


def test_get_version_close_failure_does_not_mask_version_not_found_error(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed round-25 audit finding: round 24's
    own fix taught `_close()` to raise `StorageAccessError` on a close-time
    flush failure -- but every call site except `_head_meta()`'s own
    (which has a DIFFERENT reason to guard its call) invoked it from an
    unguarded `finally:`. By ordinary Python `finally` semantics, an
    exception raised THERE replaces whatever exception was already
    propagating from the `try` body -- so a client requesting a version
    that genuinely doesn't exist got a raw 500 (`StorageAccessError`)
    instead of the correct 404 (`VersionNotFoundError`) whenever the
    storage engine also had a close-time flush hiccup at that exact
    moment. `_close_in_finally()` closes this by only letting the close
    failure surface when nothing else was already propagating."""
    storage.write_page("foo.md", "hello world", author="alice")

    class FailingCloseStream:
        def __init__(self, real):
            self._real = real
            self._raised_once = False

        def close(self):
            if not self._raised_once:
                self._raised_once = True
                raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self._real, name)

    real_close = LocalFileStorage._close

    def close_with_failing_stream(rcs, rel_path):
        rcs.stream = FailingCloseStream(rcs.stream)
        real_close(rcs, rel_path)

    LocalFileStorage._close = staticmethod(close_with_failing_stream)
    try:
        with pytest.raises(VersionNotFoundError):
            storage.get_version("foo.md", "99.99")
    finally:
        LocalFileStorage._close = staticmethod(real_close)


def test_write_page_close_failure_does_not_mask_page_conflict_error(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the identical masking hazard
    applied to write_page()'s own PageConflictError (a stale If-Match) --
    a client whose optimistic-concurrency PUT correctly failed a
    precondition could get a bare StorageAccessError instead of the 412
    PageConflictError (with the expected_version/current_version details
    a real client's retry logic needs)."""
    storage.write_page("foo.md", "hello world", author="alice")

    class FailingCloseStream:
        def __init__(self, real):
            self._real = real
            self._raised_once = False

        def close(self):
            if not self._raised_once:
                self._raised_once = True
                raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self._real, name)

    real_close = LocalFileStorage._close

    def close_with_failing_stream(rcs, rel_path):
        rcs.stream = FailingCloseStream(rcs.stream)
        real_close(rcs, rel_path)

    LocalFileStorage._close = staticmethod(close_with_failing_stream)
    try:
        with pytest.raises(PageConflictError):
            storage.write_page("foo.md", "new content", author="bob", if_match='"0.9"')
    finally:
        LocalFileStorage._close = staticmethod(real_close)


def test_close_in_finally_still_raises_when_nothing_else_was_propagating(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: `_close_in_finally()` must not
    become a blanket "always swallow close failures" -- when the try body
    itself succeeded cleanly (no other exception in flight), a close-time
    failure is the ONLY problem to report and must still surface as
    `StorageAccessError`, exactly like round 24's own fix intended."""
    storage.write_page("foo.md", "hello\n", author="alice")

    class FailingCloseStream:
        def __init__(self, real):
            self._real = real
            self._raised_once = False

        def close(self):
            if not self._raised_once:
                self._raised_once = True
                raise OSError(28, "No space left on device")

        def __getattr__(self, name):
            return getattr(self._real, name)

    real_close = LocalFileStorage._close

    def close_with_failing_stream(rcs, rel_path):
        rcs.stream = FailingCloseStream(rcs.stream)
        real_close(rcs, rel_path)

    LocalFileStorage._close = staticmethod(close_with_failing_stream)
    try:
        with pytest.raises(StorageAccessError):
            storage.write_page("foo.md", "world\n", author="alice")
    finally:
        LocalFileStorage._close = staticmethod(real_close)


# -- regression tests for round-26 audit findings -------------------------


def test_atomic_write_does_not_leak_a_temp_file_when_write_text_itself_fails(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed major round-26 audit finding:
    round-22's own fix (see `test_write_page_does_not_leak_a_temp_file_when_the_final_rename_fails`
    above) only cleans up the orphaned `.tmp-<uuid>` file for failures
    happening AFTER `tmp_path.write_text(...)` already succeeded (the
    hard-link recheck, `tmp_path.replace(path)`) -- its own comment
    explicitly assumed `write_text()` itself "already durably wrote
    `tmp_path` to disk" without ever failing. That's false: ENOSPC
    (disk-full mid-write), a permission/ACL flap on the containing
    directory, or a transient I/O error on a synced/network mount can all
    raise OSError out of `write_text()` after it has partially written
    `tmp_path` -- and until this fix, that exact failure propagated
    straight out of `_atomic_write()`, bypassing the round-22 cleanup
    entirely and leaking the same class of invisible, unbounded-growth
    orphan the round-22 fix was built to prevent, just via the ONE
    filesystem call that fix's try block didn't cover.

    Round 38 replaced `_atomic_write()`'s plain `tmp_path.write_text()`
    with `os.open(tmp_path, ..., 0o600)` + `os.fdopen(fd, "w").write(...)`
    (closing a *different*, unrelated round-38 finding -- see that
    method's own comment), so this test's simulated write-time failure
    moves with it: monkeypatching `os.open`/`os.fdopen` instead of
    `Path.write_text`, scoped to exactly the `.tmp-<uuid>` file's own fd
    (not every fd this process opens during the write) via the fd number
    `os.open` hands back for it."""
    storage.write_page("foo.md", "hello\n", author="alice")

    real_open = os.open
    tmp_fds: set[int] = set()

    def tracking_open(path, flags, mode=0o777, *args, **kwargs):
        fd = real_open(path, flags, mode, *args, **kwargs)
        if ".tmp-" in os.path.basename(str(path)):
            tmp_fds.add(fd)
        return fd

    monkeypatch.setattr(os, "open", tracking_open)

    real_fdopen = os.fdopen

    def failing_fdopen(fd, *args, **kwargs):
        file_obj = real_fdopen(fd, *args, **kwargs)
        if fd not in tmp_fds:
            return file_obj
        real_write = file_obj.write

        def failing_write(data):
            # Simulate a real partial write (ENOSPC mid-write): some bytes
            # really do land on disk before the failure -- exercising the
            # same "tmp_path may already exist, possibly non-empty" case
            # `missing_ok=True` in the cleanup handles.
            real_write(data[:1])
            file_obj.flush()
            raise OSError(28, "No space left on device")

        file_obj.write = failing_write
        return file_obj

    monkeypatch.setattr(os, "fdopen", failing_fdopen)

    with pytest.raises(InvalidPagePathError):
        storage.write_page("foo.md", "new content\n", author="bob")

    monkeypatch.undo()  # restore Path.write_text before iterating storage.root below
    leftovers = [p for p in storage.root.iterdir() if ".tmp-" in p.name]
    assert leftovers == [], f"orphaned temp file(s) left behind: {leftovers}"

    # The original content must remain untouched -- the failed write must
    # not have corrupted or partially overwritten the live page.
    assert storage.read_page("foo.md").content == "hello\n"


# -- regression tests for round-27 audit findings -------------------------


def test_hard_linked_history_file_is_refused_not_silently_corrupted_on_write(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed major round-27 audit finding:
    _refuse_if_hard_linked() (round 23/24) was only ever called against
    page_path (the live .md file), never history_path (the .srcs file) --
    leaving exactly the hazard the hard-link-defense mechanism exists to
    close, just on the OTHER file this class mutates. SimpleRCS.commit()
    rewrites .srcs via seek()+write()+truncate() on the SAME inode (in
    place, not an atomic rename like _atomic_write() uses for the .md
    file) -- a hard-linked .srcs file is therefore even worse off once
    mutated than a hard-linked .md file: every other name sharing that
    inode is silently corrupted (or exposed to a torn intermediate write)
    in place, with no error anywhere. A realistic, non-contrived trigger:
    `rsync -a --link-dest=/backup/prev` hard-links everything under
    WIKI_ROOT, .srcs/ included, as part of an ordinary incremental
    backup."""
    storage.write_page("notes.md", "original\n", author="alice")
    history_path = storage._history_fs_path("notes.md")
    backup_path = history_path.with_name(history_path.name + ".bak")
    os.link(history_path, backup_path)

    with pytest.raises(StorageCorruptionError):
        storage.write_page("notes.md", "edit\n", author="alice")

    # Untouched -- refused before any commit happened, so the backup's
    # .srcs file (and therefore the live page's own history) is intact.
    assert storage.read_page("notes.md").content == "original\n"
    assert history_path.stat().st_ino == backup_path.stat().st_ino


def test_hard_linked_history_file_is_refused_not_silently_corrupted_on_delete(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: delete_page() must refuse a
    hard-linked .srcs file too, not just write_page()."""
    storage.write_page("notes.md", "original\n", author="alice")
    history_path = storage._history_fs_path("notes.md")
    backup_path = history_path.with_name(history_path.name + ".bak")
    os.link(history_path, backup_path)

    with pytest.raises(StorageCorruptionError):
        storage.delete_page("notes.md", author="alice")

    assert storage.read_page("notes.md").content == "original\n"


def test_write_page_of_a_never_hard_linked_history_file_is_unaffected(storage: LocalFileStorage) -> None:
    """Regression guard: the fix above must not false-positive on an
    ordinary .srcs file that was never hard-linked at all (st_nlink == 1)."""
    storage.write_page("plain.md", "v1\n", author="alice")
    written = storage.write_page("plain.md", "v2\n", author="alice")
    assert written.content == "v2\n"


def test_write_page_catches_a_history_hard_link_created_immediately_before_the_commit(
    storage: LocalFileStorage,
) -> None:
    """Regression test for the round-27 fix's TOCTOU-minimizing re-check:
    the early history_path check at the top of write_page() ran well
    before the actual mutating rcs.commit() -- a real mkdir/SimpleRCS-open/
    rcs.log()/precondition-check window sat in between, during which a
    hard link created by something OUTSIDE this class's API was invisible
    to the check that already ran and passed. The re-check immediately
    before the commit call closes that window to the same minimum
    write_page()'s own page_path re-check (round 24) already gets."""
    storage.write_page("foo.md", "original\n", author="alice")
    history_path = storage._history_fs_path("foo.md")
    backup_path = history_path.with_name(history_path.name + ".bak")

    real_log = SimpleRCS.log

    def log_then_race_a_hardlink(self, *args, **kwargs):
        if not backup_path.exists():
            os.link(history_path, backup_path)  # lands as late as this test can inject it
        return real_log(self, *args, **kwargs)

    SimpleRCS.log = log_then_race_a_hardlink
    try:
        with pytest.raises(StorageCorruptionError):
            storage.write_page("foo.md", "EDITED\n", author="bob")
    finally:
        SimpleRCS.log = real_log

    assert storage.read_page("foo.md").content == "original\n", (
        "write must not have gone through once the race was detected"
    )


def test_delete_page_catches_a_history_hard_link_created_immediately_before_the_tombstone(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: delete_page()'s own re-check,
    immediately before the tombstone commit, must catch the identical
    late-arriving hard link on the .srcs file. `if_match="*"` is used
    (rather than an unconditional delete) specifically so the injection
    point -- `rcs.log()`, which delete_page() only calls at all inside its
    If-Match handling -- is actually reached in the window this test needs
    to land the hard link in."""
    storage.write_page("foo.md", "secret\n", author="alice")
    history_path = storage._history_fs_path("foo.md")
    backup_path = history_path.with_name(history_path.name + ".bak")

    real_log = SimpleRCS.log

    def log_then_race_a_hardlink(self, *args, **kwargs):
        if not backup_path.exists():
            os.link(history_path, backup_path)
        return real_log(self, *args, **kwargs)

    SimpleRCS.log = log_then_race_a_hardlink
    try:
        with pytest.raises(StorageCorruptionError):
            storage.delete_page("foo.md", author="bob", if_match="*")
    finally:
        SimpleRCS.log = real_log

    assert storage.read_page("foo.md").content == "secret\n", (
        "delete must not have gone through once the race was detected"
    )


# -- regression tests for round-28 audit findings -------------------------


def test_write_page_preserves_existing_file_permission_bits(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed minor round-28 audit finding:
    _atomic_write() creates `tmp_path` fresh via `Path.write_text()`
    (mode derived from the process umask, typically 0o644) and then
    atomically replaces the destination with `tmp_path.replace(path)` --
    standard POSIX rename semantics swap the new inode in wholesale, so
    any non-default permission an admin (or another tool) had
    deliberately set on an existing page (e.g. `chmod 600 sensitive.md`
    to restrict it to only the wiki-serving user) used to be silently
    reset to the default mode on the very next edit made through
    write_page(), with no warning anywhere."""
    storage.write_page("secret.md", "v1\n", author="alice")
    page_path = storage.root / "secret.md"
    os.chmod(page_path, 0o600)
    assert (page_path.stat().st_mode & 0o777) == 0o600

    storage.write_page("secret.md", "v2\n", author="alice")

    assert (page_path.stat().st_mode & 0o777) == 0o600, "existing permission bits must survive an edit"


def test_write_page_of_a_brand_new_page_is_left_readable_and_writable_by_its_owner(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: a brand-new page (nothing to
    preserve permissions FROM) must not be affected -- it must not come out
    at 0, nor stuck at the 0o600 its temp file is created at.

    This test's name and docstring used to say "the normal umask-derived
    mode" (corrected in round 47). Since round 38 `_atomic_write()` chmods a
    brand-new page to a literal 0o644 that is independent of the process
    umask, by explicit design and for the reason its own comment gives --
    there is no race-free way to read a umask. The exact value is pinned by
    `test_write_page_of_a_brand_new_page_is_not_left_locked_at_the_temp_files_0600`
    below; this one only pins the owner bits, which is all its assertion can
    actually see."""
    storage.write_page("new.md", "v1\n", author="alice")
    page_path = storage.root / "new.md"
    assert page_path.stat().st_mode & 0o600 == 0o600


# -- regression tests for round-38 audit findings -------------------------


def test_atomic_write_creates_the_temp_file_at_a_restrictive_mode_from_the_start(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed round-38 audit finding:
    `_atomic_write()` used to create `tmp_path` via plain `write_text()`
    (mode derived from the process umask, typically 0o644 -- world-
    readable) and only `chmod` it to match an EXISTING destination's real
    (possibly-restrictive) mode AFTER the new content was already fully
    written -- so for the exact "admin `chmod 600 sensitive.md`" scenario
    round 28's fix (test above) targets, the brand-new content sat on disk
    more permissively than the destination itself for the whole write, up
    to this app's own 20MB content cap. `tmp_path` is now created directly
    at 0o600 via `os.open()`, verified here by capturing its mode the
    instant it's created (before any content is written or it's renamed
    into place) -- not by racing a poller against the real write, which
    would be nondeterministic."""
    storage.write_page("secret.md", "v1\n", author="alice")
    os.chmod(storage.root / "secret.md", 0o600)

    observed_modes: list[int] = []
    real_open = os.open

    def observing_open(path, flags, mode=0o777, *args, **kwargs):
        fd = real_open(path, flags, mode, *args, **kwargs)
        if ".tmp-" in os.path.basename(str(path)):
            observed_modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
        return fd

    monkeypatch.setattr(os, "open", observing_open)

    storage.write_page("secret.md", "v2\n", author="alice")

    assert observed_modes == [0o600], (
        f"temp file was created at {[oct(m) for m in observed_modes]} instead of restricted to 0o600 from creation"
    )
    # And the final, renamed-into-place file still ends up matching the
    # destination's real mode -- round 28's own guarantee, unaffected.
    assert (storage.root / "secret.md").stat().st_mode & 0o777 == 0o600


def test_write_page_of_a_brand_new_page_is_not_left_locked_at_the_temp_files_0600(
    storage: LocalFileStorage,
) -> None:
    """Companion to the test above: a brand-new page (nothing to inherit a
    mode from) must end up at the conventional default file mode (0o644),
    not permanently stuck at the 0o600 its temp file is now created at --
    that would be a new, unasked-for default-permission regression for
    every ordinary page this app writes, not just the deliberately-
    restricted ones round 28/38 care about."""
    storage.write_page("new.md", "v1\n", author="alice")
    mode = (storage.root / "new.md").stat().st_mode & 0o777
    assert mode == 0o644, f"expected the conventional default 0o644, got {oct(mode)}"


# -- regression tests for round-29 audit findings -------------------------


def test_read_page_does_not_trust_a_corrupted_head_entry(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed minor round-29 audit finding:
    every OTHER method that peeks at HEAD metadata (write_page()'s/
    delete_page()'s own pre-commit peeks, get_history(), get_version(),
    diff_versions()) checks for SimpleRCS's documented HEAD-detection
    false-positive corruption signature (blank author AND blank date)
    and refuses to trust it -- _head_meta() (backing read_page() and
    list_pages()) was the sole exception, silently returning the
    corrupted entry's `ver` as a normal, successful GET's version/ETag."""
    storage.write_page("a.md", "hello world\n", author="alice", message="initial")
    _poison_the_history_out_of_band(storage, "a.md")

    # The corrupted HEAD entry must NOT be surfaced as a normal,
    # successful read -- degrades to the same "no history yet" shape a
    # live file with no history at all already reports.
    page = storage.read_page("a.md")
    assert page.version == ""
    assert page.author == ""
    assert page.date == ""


def test_list_pages_does_not_trust_a_corrupted_head_entry(storage: LocalFileStorage) -> None:
    """Regression guard for the fix above: list_pages() (backing GET
    /pages, the sidebar on every HTML page, and get_recent_changes())
    shares the identical _head_meta() call site and must be protected
    the same way."""
    storage.write_page("a.md", "hello world\n", author="alice", message="initial")
    _poison_the_history_out_of_band(storage, "a.md")

    pages = storage.list_pages()
    assert len(pages) == 1
    assert pages[0].version == ""
    assert pages[0].author == ""


def test_read_page_of_ordinary_history_is_unaffected_by_the_head_corruption_check(
    storage: LocalFileStorage,
) -> None:
    """Regression guard: the fix above must not false-positive on an
    ordinary, uncorrupted page's real metadata."""
    written = storage.write_page("plain.md", "v1\n", author="alice", message="initial")
    page = storage.read_page("plain.md")
    assert page.version == written.version == "1.0"
    assert page.author == "alice"


# -- regression tests for round-31 audit findings -------------------------


def test_write_page_catches_a_hard_link_created_during_the_seed_commit(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed minor round-31 audit finding: the
    hard-link recheck immediately before the real content commit used to
    be gated on the STALE, entry-time `history_exists` flag -- so on a
    live-but-history-less page (e.g. synced in via Dropbox/JuiceFS,
    matching this module's own documented first-class scenario), the
    recheck was skipped entirely, even though the seed commit that runs
    just before it (to preserve the pre-existing content as a real
    history entry) already durably creates and writes real content to
    `history_path` -- a genuine window an external hard link (this
    module's own docstring cites `rsync -a --link-dest=...` incremental
    backups as a realistic trigger) could land in before the SECOND,
    real commit's own in-place seek+write+truncate mutation. Simulated
    here by injecting the hard link as a side effect of the FIRST
    SimpleRCS.commit() call (the seed commit) -- landing exactly in the
    window the round-31 fix closes."""
    storage.root.mkdir(parents=True, exist_ok=True)
    page_path = storage.root / "notes.md"
    page_path.write_text("pre-existing content, no .srcs history yet\n")
    history_path = storage._history_fs_path("notes.md")
    backup_path = history_path.with_name(history_path.name + ".bak")

    real_commit = SimpleRCS.commit
    calls = []

    def commit_then_race_a_hardlink_on_first_call(self, *args, **kwargs):
        calls.append(1)
        result = real_commit(self, *args, **kwargs)
        if len(calls) == 1:
            # Lands right after the SEED commit (the first call) durably
            # wrote history_path -- before the second, real commit runs.
            os.link(history_path, backup_path)
        return result

    SimpleRCS.commit = commit_then_race_a_hardlink_on_first_call
    try:
        with pytest.raises(StorageCorruptionError):
            storage.write_page("notes.md", "a brand new edit\n", author="alice")
    finally:
        SimpleRCS.commit = real_commit

    # Untouched -- refused before the real edit's own mutating commit.
    assert page_path.read_text() == "pre-existing content, no .srcs history yet\n"


def test_delete_page_catches_a_hard_link_created_during_the_seed_commit(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: delete_page()'s own tombstone
    commit (after an identical seed commit) must be protected the same
    way."""
    storage.root.mkdir(parents=True, exist_ok=True)
    page_path = storage.root / "notes.md"
    page_path.write_text("pre-existing content, no .srcs history yet\n")
    history_path = storage._history_fs_path("notes.md")
    backup_path = history_path.with_name(history_path.name + ".bak")

    real_commit = SimpleRCS.commit
    calls = []

    def commit_then_race_a_hardlink_on_first_call(self, *args, **kwargs):
        calls.append(1)
        result = real_commit(self, *args, **kwargs)
        if len(calls) == 1:
            os.link(history_path, backup_path)
        return result

    SimpleRCS.commit = commit_then_race_a_hardlink_on_first_call
    try:
        with pytest.raises(StorageCorruptionError):
            storage.delete_page("notes.md", author="alice")
    finally:
        SimpleRCS.commit = real_commit

    # Untouched -- refused before the tombstone commit's own mutation,
    # and before the final unlink (which only runs after a successful commit).
    assert page_path.read_text() == "pre-existing content, no .srcs history yet\n"


# -- regression tests for round-32 audit findings -------------------------


def test_delete_page_without_if_match_still_refuses_a_known_corrupted_head(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-32 audit finding:
    delete_page()'s pre-commit HEAD-corruption peek (the same
    blank-author+date signature check write_page()/get_history()/
    get_version()/diff_versions() all unconditionally guard against) used
    to live entirely inside `if if_match is not None:` -- so a bare
    `DELETE` with no If-Match (the ordinary, most common way this app's
    own API exposes deletion; there's no natural If-Match value to send
    for "just delete this page") never even peeked at the current HEAD
    before committing the '[deleted]' tombstone, silently discarding a
    page whose history is already known-corrupted -- exactly what every
    sibling read/write method correctly refuses to do."""
    storage.write_page("a.md", "hello world\n", author="alice", message="initial")
    _poison_the_history_out_of_band(storage, "a.md")

    # Every sibling read/write already correctly refuses to trust the
    # now-corrupted history:
    with pytest.raises(StorageCorruptionError):
        storage.get_history("a.md")
    with pytest.raises(StorageCorruptionError):
        storage.write_page("a.md", "new content\n", author="carol", message="fix")

    # A plain DELETE (no If-Match) must refuse too, not silently succeed.
    with pytest.raises(StorageCorruptionError):
        storage.delete_page("a.md", author="dave")

    # And the page must still be there -- not silently removed.
    assert storage.page_exists("a.md")


def test_delete_page_with_if_match_still_refuses_a_known_corrupted_head(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the pre-existing If-Match path
    (which already had this guard before round 32) must be completely
    unaffected by moving the peek out of its conditional block."""
    storage.write_page("a.md", "hello world\n", author="alice", message="initial")
    _poison_the_history_out_of_band(storage, "a.md")

    with pytest.raises(StorageCorruptionError):
        storage.delete_page("a.md", author="dave", if_match='"1.0"')
    assert storage.page_exists("a.md")


# -- regression tests for round-33 audit findings -------------------------


def test_delete_page_refuses_when_the_tombstone_commit_itself_is_corrupted(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed CRITICAL round-33 audit finding:
    delete_page()'s tombstone commit (`rcs.commit("", author=author,
    log="[deleted]")`) had zero post-commit corruption check, unlike
    write_page()'s own (round-33-hardened) defense. Since a tombstone's
    content is unconditionally "", write_page()'s content-round-trip
    check can never apply here -- but the SAME underlying SimpleRCS
    HEAD-detection false-positive bug can be triggered by the `author`
    field alone (an entirely ordinary, realistic display name, e.g.
    "whoever @admin" -- this codebase's own established non-adversarial
    trigger example), silently corrupting the tombstone's own metadata
    with nothing here noticing. Before this fix, an ordinary DELETE with
    such an author returned a clean 204 while permanently bricking the
    page's history."""
    storage.write_page("del-poison.md", "Some real page content here.\n", author="alice")

    with pytest.raises(StorageCorruptionError):
        storage.delete_page("del-poison.md", author="whoever @admin")

    # Not silently removed -- the live file must still be there, intact.
    assert storage.page_exists("del-poison.md")
    assert storage.read_page("del-poison.md").content == "Some real page content here.\n"


def test_delete_page_with_an_ordinary_author_is_completely_unaffected(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: an ordinary, non-triggering
    author must delete cleanly, exactly as before."""
    storage.write_page("ordinary.md", "hello\n", author="alice")
    storage.delete_page("ordinary.md", author="bob")
    assert not storage.page_exists("ordinary.md")


def test_write_page_refuses_a_blank_content_write_corrupted_via_the_author_field(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-33 audit finding:
    write_page()'s only defense against SimpleRCS's HEAD-detection
    false-positive bug (`if content.strip() and not
    stored_content.strip():`) is unconditionally skipped whenever the
    caller's own new content is itself blank/whitespace-only -- even
    though the SAME bug can be triggered by the `author` (or `message`)
    field, both written into the identical raw .srcs block as `content`.
    Before this fix, `write_page("x.md", "", author="whoever @admin")`
    looked like a clean success but permanently corrupted the page's
    history metadata."""
    with pytest.raises(StorageCorruptionError):
        storage.write_page("empty-poison.md", "", author="whoever @admin")


def test_write_page_refuses_a_blank_content_write_corrupted_via_the_message_field(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the identical corruption
    signature reproduces via the `message` field too, not just
    `author`."""
    with pytest.raises(StorageCorruptionError):
        storage.write_page("empty-poison2.md", "", author="alice", message="changelog: version @2")


def test_write_page_of_legitimately_blank_content_is_still_accepted(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: a genuinely blank page, with
    ordinary author/message values that don't trigger SimpleRCS's bug,
    must still write successfully -- this isn't a blanket rejection of
    blank content."""
    page = storage.write_page("legit-blank.md", "", author="alice", message="placeholder")
    assert page.content == ""
    assert page.version


def test_write_page_directory_collision_forward_does_not_phantom_commit_history(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-33 audit finding: writing
    'foo.md/bar.md' after 'foo.md' already exists used to sail all the way
    through SimpleRCS open/log/precondition-check/commit -- a real,
    durable history commit -- and only fail afterward, at the LIVE-file
    mkdir stage, with a 400 that gave zero indication the write had
    already been persisted. The 400 must now be raised BEFORE any commit,
    so no phantom history exists for the losing path afterward."""
    storage.write_page("foo.md", "content A\n", author="alice")

    with pytest.raises(InvalidPagePathError):
        storage.write_page("foo.md/bar.md", "content B\n", author="alice")

    # No phantom history was ever committed for the losing path.
    with pytest.raises(PageNotFoundError):
        storage.get_history("foo.md/bar.md")
    assert not storage.page_exists("foo.md/bar.md")
    # And the original page is completely untouched.
    assert storage.read_page("foo.md").content == "content A\n"


def test_write_page_directory_collision_reverse_does_not_phantom_commit_history(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above, opposite ordering: writing
    'foo.md' after 'foo.md/bar.md' already exists (making 'foo.md' a real
    directory, not a writable file) must be refused just as cleanly, with
    no phantom commit."""
    storage.write_page("foo.md/bar.md", "content B\n", author="alice")

    with pytest.raises(InvalidPagePathError):
        storage.write_page("foo.md", "content A\n", author="alice")

    with pytest.raises(PageNotFoundError):
        storage.get_history("foo.md")
    assert not storage.page_exists("foo.md")
    assert storage.read_page("foo.md/bar.md").content == "content B\n"


def test_write_page_directory_collision_check_does_not_reject_legitimate_nested_pages(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: ordinary, non-colliding nested
    pages (a real, common, supported shape -- e.g. a "notes/" folder of
    pages) must be completely unaffected, including re-editing an
    already-written nested page."""
    storage.write_page("notes/foo.md", "a\n", author="alice")
    storage.write_page("notes/bar.md", "b\n", author="alice")
    storage.write_page("notes/sub/baz.md", "c\n", author="alice")
    # Re-editing an existing nested page must still work.
    page = storage.write_page("notes/foo.md", "a2\n", author="alice")
    assert page.content == "a2\n"


# -- regression tests for round-34 audit findings -------------------------


def test_concurrent_writes_to_colliding_directory_paths_do_not_phantom_commit_history(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-34 audit finding: round
    33's _check_no_directory_collision() closed the SEQUENTIAL version of
    the "foo.md" vs "foo.md/bar.md" collision bug (checking up front,
    before SimpleRCS is ever opened) -- but that check had no mutual
    exclusion against a write to the OTHER, colliding path, since
    "foo.md" and "foo.md/bar.md" are two different rel_path identities
    with two independent _lock_for() locks. Two concurrent writers could
    both pass the collision check before either touched disk, then both
    durably commit real SimpleRCS history before the live-tree write
    discovered the collision -- leaving the loser's history permanently
    orphaned (readable via get_history() with no live page, and no way
    to ever write that path again). Fixed via _locked_for_write(), which
    also holds every ancestor prefix's lock, so any two colliding writes
    now genuinely serialize against each other."""
    barrier = threading.Barrier(2)
    results = {}

    def write_a() -> None:
        barrier.wait()
        try:
            storage.write_page("foo.md", "content A\n", author="alice")
            results["a"] = "ok"
        except Exception as exc:  # noqa: BLE001 -- deliberately broad, see assertion below
            results["a"] = exc

    def write_b() -> None:
        barrier.wait()
        try:
            storage.write_page("foo.md/bar.md", "content B\n", author="bob")
            results["b"] = "ok"
        except Exception as exc:  # noqa: BLE001
            results["b"] = exc

    t1 = threading.Thread(target=write_a)
    t2 = threading.Thread(target=write_b)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Exactly one of the two must have won -- the other must have been
    # cleanly rejected with InvalidPagePathError (the pre-existing
    # collision-detection error), not silently "succeeded" with a
    # corrupted outcome.
    outcomes = {results["a"], results["b"]}
    assert "ok" in outcomes
    losers = [v for v in (results["a"], results["b"]) if v != "ok"]
    assert len(losers) == 1
    assert isinstance(losers[0], InvalidPagePathError)

    # The critical assertion: the LOSING path must have NO history at
    # all -- not a permanently orphaned phantom commit.
    if results["a"] != "ok":
        with pytest.raises(PageNotFoundError):
            storage.get_history("foo.md")
        assert not storage.page_exists("foo.md")
    if results["b"] != "ok":
        with pytest.raises(PageNotFoundError):
            storage.get_history("foo.md/bar.md")
        assert not storage.page_exists("foo.md/bar.md")


def test_concurrent_writes_to_unrelated_sibling_pages_are_unaffected(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the accepted tradeoff (writes
    to unrelated sibling pages sharing a parent directory now briefly
    contend on that shared prefix lock) must still let both writes
    complete successfully with no error -- only genuinely colliding
    paths should ever be rejected."""
    barrier = threading.Barrier(2)
    results = {}

    def write_foo() -> None:
        barrier.wait()
        results["foo"] = storage.write_page("notes/foo.md", "a\n", author="alice")

    def write_bar() -> None:
        barrier.wait()
        results["bar"] = storage.write_page("notes/bar.md", "b\n", author="bob")

    t1 = threading.Thread(target=write_foo)
    t2 = threading.Thread(target=write_bar)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert results["foo"].content == "a\n"
    assert results["bar"].content == "b\n"
    assert storage.page_exists("notes/foo.md")
    assert storage.page_exists("notes/bar.md")


# -- regression tests for round-35 audit findings -------------------------


def test_delete_page_of_never_existed_page_leaves_no_stray_history_file(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-35 audit finding:
    delete_page() unconditionally opens SimpleRCS (which physically
    creates a real, zero-commit .srcs file as a side effect the moment
    it's constructed) BEFORE checking whether the page actually exists.
    Unlike the seed-commit branch's own OSError/UnicodeDecodeError
    handlers -- which correctly call _remove_stray_zero_commit_history_file()
    to undo this side effect before re-raising -- the plain
    PageNotFoundError path for a genuinely never-existed page never did,
    leaving a permanent stray .srcs file behind: a page that never
    existed and still correctly 404s on GET /pages/{path} gets a
    200-with-empty-list GET /pages/{path}/history forever after."""
    with pytest.raises(PageNotFoundError):
        storage.delete_page("ghost.md", author="alice")

    srcs_path = storage.root / ".srcs" / "ghost.md.srcs"
    assert not srcs_path.exists(), "delete_page() left a stray zero-commit history file behind"
    with pytest.raises(PageNotFoundError):
        storage.get_history("ghost.md")


def test_delete_page_with_if_match_against_a_never_existed_page_leaves_no_stray_history_file(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the identical stray-file leak
    reproduces via the existing round-21 If-Match-against-a-never-existed-
    page codepath (412, not 404) -- that path needs the same cleanup."""
    with pytest.raises(PageConflictError):
        storage.delete_page("ghost2.md", author="alice", if_match="*")

    srcs_path = storage.root / ".srcs" / "ghost2.md.srcs"
    assert not srcs_path.exists(), "delete_page() left a stray zero-commit history file behind"
    with pytest.raises(PageNotFoundError):
        storage.get_history("ghost2.md")


def test_delete_page_of_a_real_page_is_unaffected_by_the_stray_file_cleanup_fix(
    storage: LocalFileStorage,
) -> None:
    """Regression guard: the fix must only clean up a file THIS call's own
    SimpleRCS() constructor just created -- a real, pre-existing page's
    history must never be touched by it."""
    storage.write_page("real.md", "hello\n", author="alice")
    storage.delete_page("real.md", author="alice")

    history = storage.get_history("real.md")
    assert len(history) == 2
    assert history[0].message == "[deleted]"


def test_history_dirname_as_a_dangling_symlink_raises_storage_misconfigured(
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed HIGH round-35 audit finding:
    round 34's dangling-symlink fix for _check_root_is_usable() (WIKI_ROOT
    itself) was never applied to history_dirname (the .srcs tree), even
    though this module's own docstring already treats .srcs as a
    first-class, independently-locatable thing -- and it's a realistic
    separate mount in exactly the deployment shapes this module already
    documents (Dropbox/JuiceFS sync, a dedicated history volume). Before
    this fix, a dangling .srcs symlink made get_history() silently return
    200 [] instead of any indication real history exists but is
    unreachable, read_page() silently reported blank version/author/date/
    message for content with genuinely real metadata on disk, and
    write_page() failed with a 400 InvalidPagePathError blaming the
    client's specific page path for what is actually a global deployment
    problem."""
    root = tmp_path / "wiki"
    storage = LocalFileStorage(root=root, history_dirname=".srcs")
    storage.write_page("foo.md", "version one\n", author="alice")
    storage.write_page("foo.md", "version two\n", author="alice")
    assert len(storage.get_history("foo.md")) == 2

    # Simulate the .srcs mount going away: move it aside and replace it
    # with a symlink to a target that doesn't exist.
    srcs_dir = root / ".srcs"
    moved = tmp_path / "moved_srcs"
    shutil.move(str(srcs_dir), str(moved))
    os.symlink(tmp_path / "nonexistent_mount_point", srcs_dir)

    fresh_storage = LocalFileStorage(root=root, history_dirname=".srcs")
    with pytest.raises(StorageMisconfiguredError):
        fresh_storage.get_history("foo.md")
    with pytest.raises(StorageMisconfiguredError):
        fresh_storage.read_page("foo.md")
    with pytest.raises(StorageMisconfiguredError):
        fresh_storage.write_page("foo.md", "new content\n", author="alice", if_match='""')


def test_history_dirname_that_is_a_regular_file_also_raises_storage_misconfigured(
    tmp_path: Path,
) -> None:
    """Regression guard for the fix above: the sibling "exists but isn't a
    directory" case (an operator/sync-tool accident placing a plain file
    named ".srcs" under root) must be caught too, mirroring
    _check_root_is_usable()'s own identical check for root."""
    root = tmp_path / "wiki"
    root.mkdir(parents=True)
    (root / ".srcs").write_text("I'm a file, not a directory")

    storage = LocalFileStorage(root=root, history_dirname=".srcs")
    with pytest.raises(StorageMisconfiguredError):
        storage.write_page("foo.md", "x", author="alice")


def test_history_dirname_check_does_not_affect_the_normal_first_run_state(
    storage: LocalFileStorage,
) -> None:
    """Regression guard: a history_dirname that simply doesn't exist yet
    (the ordinary, supported first-run state) must not raise -- only a
    dangling symlink or a wrong-kind-of-thing should."""
    written = storage.write_page("foo.md", "hello\n", author="alice")
    assert written.content.strip() == "hello"


def test_delete_page_removes_the_now_empty_parent_directory_it_created(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed MEDIUM round-35 audit finding:
    write_page() creates real on-disk directories for a nested page path
    (page_path.parent.mkdir(parents=True)), but delete_page() never
    removed the now-possibly-empty parent directory afterward -- leaving
    it behind FOREVER. A subsequent write_page() at the exact name that
    used to be a directory prefix (an ordinary top-level page a user has
    every reason to expect works once the only nested page is gone) was
    then PERMANENTLY rejected by _check_no_directory_collision()'s
    reverse-collision check, with a misleading error message claiming a
    page is nested there when the wiki has none, and no API-level way to
    recover."""
    storage.write_page("foo.md/bar.md", "hello nested\n", author="alice")
    assert (storage.root / "foo.md").is_dir()

    storage.delete_page("foo.md/bar.md", author="alice")
    assert not (storage.root / "foo.md").exists(), "delete_page() left an orphaned empty parent directory"

    # The whole point: recreating "foo.md" as a flat page now works.
    page = storage.write_page("foo.md", "new flat content\n", author="alice")
    assert page.content == "new flat content\n"


def test_delete_page_does_not_remove_a_parent_directory_still_shared_by_a_sibling_page(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: deleting one of several sibling
    nested pages must NOT remove their shared parent directory -- other
    pages still need it."""
    storage.write_page("notes/foo.md", "a\n", author="alice")
    storage.write_page("notes/bar.md", "b\n", author="alice")

    storage.delete_page("notes/foo.md", author="alice")

    assert (storage.root / "notes").is_dir()
    assert storage.read_page("notes/bar.md").content == "b\n"


def test_delete_page_of_a_flat_top_level_page_is_unaffected_by_the_cleanup_fix(
    storage: LocalFileStorage,
) -> None:
    """Regression guard: deleting an ordinary, non-nested page (whose
    parent IS root itself) must never attempt to remove root."""
    storage.write_page("flat.md", "hello\n", author="alice")
    storage.delete_page("flat.md", author="alice")
    assert storage.root.is_dir()
    assert not storage.page_exists("flat.md")


def test_delete_page_removes_multiple_levels_of_now_empty_ancestor_directories(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: a deeply-nested page's delete
    must walk up and remove EVERY now-empty ancestor, not just the
    immediate parent."""
    storage.write_page("a.md/b/c.md", "deep\n", author="alice")
    assert (storage.root / "a.md" / "b").is_dir()

    storage.delete_page("a.md/b/c.md", author="alice")

    assert not (storage.root / "a.md").exists()
    page = storage.write_page("a.md", "now a flat page\n", author="alice")
    assert page.content == "now a flat page\n"


# -- regression tests for round-36 audit findings -------------------------


def test_list_page_paths_checks_history_dir_usability_not_just_root(
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed HIGH round-36 audit finding:
    _check_history_dir_is_usable()'s own docstring already CLAIMED it was
    called from list_page_paths() "immediately after"
    _check_root_is_usable() -- but that was never actually wired in.
    Every single-page operation (read_page/write_page/delete_page/
    get_history/get_version/diff_versions, via _normalize_rel_path())
    already checked both root AND history_dirname -- list_page_paths()
    was the one path that only checked root, so a dangling/misconfigured
    .srcs symlink made whole-wiki listings (GET /pages, the sidebar,
    GET /recent-changes, backlinks, the graph view -- everything built on
    list_page_paths()) silently return a normal 200 with every page's
    version/author/date/message blank, instead of the StorageMisconfiguredError
    a direct single-page GET on the identical broken storage already
    correctly raised."""
    root = tmp_path / "wiki"
    root.mkdir()
    (root / "foo.md").write_text("hello world")
    os.symlink(tmp_path / "nonexistent-history-target", root / ".srcs")

    storage = LocalFileStorage(root=root, history_dirname=".srcs")
    with pytest.raises(StorageMisconfiguredError):
        storage.list_page_paths()
    with pytest.raises(StorageMisconfiguredError):
        storage.list_pages()
    with pytest.raises(StorageMisconfiguredError):
        storage.get_recent_changes()
    with pytest.raises(StorageMisconfiguredError):
        storage.get_backlinks("foo.md")
    with pytest.raises(StorageMisconfiguredError):
        storage.get_link_graph()


def test_list_page_paths_is_unaffected_when_history_dir_is_genuinely_fine(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the ordinary, healthy case
    (history_dirname simply doesn't exist yet, or is a real directory)
    must be completely unaffected."""
    storage.write_page("foo.md", "hello\n", author="alice")
    assert storage.list_page_paths() == ["foo.md"]
    assert len(storage.list_pages()) == 1


def test_concurrent_delete_and_sibling_write_do_not_race_on_directory_cleanup(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-36 audit finding:
    delete_page() used to hold only _lock_for(rel_path) for the page
    being deleted -- never the ancestor-prefix locks _locked_for_write()
    provides (round 34, used only by write_page() until this fix). Its
    round-35 empty-ancestor-directory cleanup could therefore race with a
    concurrent write_page() to an unrelated SIBLING page under the same
    parent directory: if delete_page()'s rmdir() of the now-empty parent
    landed in the narrow window after a concurrent write's .srcs commit
    but before that write's own live-file mkdir()/temp-file write, the
    removed directory corrupted the concurrent write -- a real page's
    history got durably committed while its live file write failed with
    a misleading 400, leaving a permanently orphaned phantom commit.
    Fixed by having delete_page() also acquire the ancestor-prefix locks,
    mirroring write_page()'s own round-34 protection for the identical
    directory-prefix relationship. Run in a tight loop (not just once)
    since this is a genuine race, not a deterministic ordering."""

    def delete_bar(barrier: threading.Barrier, results: dict) -> None:
        barrier.wait()
        try:
            storage.delete_page("foo.md/bar.md", author="alice")
            results["delete"] = "ok"
        except Exception as exc:  # noqa: BLE001
            results["delete"] = exc

    def write_baz(barrier: threading.Barrier, results: dict) -> None:
        barrier.wait()
        try:
            storage.write_page("foo.md/baz.md", "baz content\n", author="bob")
            results["write"] = "ok"
        except Exception as exc:  # noqa: BLE001
            results["write"] = exc

    for _ in range(50):
        storage.write_page("foo.md/bar.md", "bar content\n", author="alice")

        barrier = threading.Barrier(2)
        results: dict = {}

        t1 = threading.Thread(target=delete_bar, args=(barrier, results))
        t2 = threading.Thread(target=write_baz, args=(barrier, results))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # The critical assertion: whatever the outcome, write_page() must
        # never report failure while a real history commit for it exists
        # -- that's the phantom-commit corruption this fix closes.
        if results.get("write") == "ok":
            assert storage.page_exists("foo.md/baz.md")
        else:
            with pytest.raises(PageNotFoundError):
                storage.get_history("foo.md/baz.md")

        # Clean up foo.md/baz.md for the next iteration, whichever state
        # it ended up in.
        if storage.page_exists("foo.md/baz.md"):
            storage.delete_page("foo.md/baz.md", author="alice")


# -- regression tests for round-37 audit findings -------------------------


def test_list_page_paths_skips_a_non_utf8_filename_and_logs_a_warning(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression test for a confirmed HIGH round-37 audit finding: on a
    POSIX filesystem permitting arbitrary bytes in filenames (ext4/xfs --
    the realistic Linux deployment target, unlike macOS/APFS which
    refuses to even create such a name), Python decodes a non-UTF-8
    filename via surrogateescape into a str containing lone surrogate
    codepoints -- silently, no exception during the scan. That
    surrogate-laden string used to flow straight into list_page_paths()'s
    return value, crashing FastAPI's JSON response serialization (GET
    /pages) AND every HTML page's sidebar rendering (present on every
    single page) with an unmapped, non-JSON 500 -- one badly-encoded
    filename anywhere under WIKI_ROOT took down the entire wiki's UI, not
    just one endpoint. Reproduced via a monkeypatched Path.rglob() (APFS
    can't create the real trigger filename directly, matching this
    finding's own verification approach)."""
    storage.write_page("real.md", "hello\n", author="alice")

    bad_path = storage.root / "bad-\udcff\udcfe.md"
    real_walk = local_storage._walk_tree

    def fake_walk(top: Path):
        # `_walk_tree()`, not `Path.rglob()` -- found auditing this in
        # round 40: list_page_paths() switched from rglob() to walk() (see
        # that method's own round-40 comment on why), so a test injecting
        # a fake non-UTF-8 filename has to inject it into the SAME
        # mechanism the method under test actually uses now, the same way
        # every other test in this file that simulates "something odd
        # showed up in the directory listing" already has to match
        # whatever real scanning primitive is currently in use.
        for dirpath, dirnames, filenames in real_walk(top):
            if dirpath == storage.root:
                filenames = [*filenames, bad_path.name]
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(local_storage, "_walk_tree", fake_walk)

    with caplog.at_level("WARNING"):
        paths = storage.list_page_paths()

    assert paths == ["real.md"]
    assert any("not valid UTF-8" in record.message for record in caplog.records)


def test_list_pages_with_a_non_utf8_filename_present_does_not_crash_serialization(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard for the fix above: list_pages() (and everything
    downstream that serializes its output to JSON/HTML) must be
    completely unaffected by a stray badly-encoded filename -- the fix
    must filter it out before it ever reaches a caller, not just avoid
    crashing list_page_paths() itself."""
    storage.write_page("real.md", "hello\n", author="alice")

    bad_path = storage.root / "bad-\udcff\udcfe.md"
    real_walk = local_storage._walk_tree

    def fake_walk(top: Path):
        # `_walk_tree()`, not `Path.rglob()` -- see the identical round-40
        # comment on the sibling test right above for why.
        for dirpath, dirnames, filenames in real_walk(top):
            if dirpath == storage.root:
                filenames = [*filenames, bad_path.name]
            yield dirpath, dirnames, filenames

    monkeypatch.setattr(local_storage, "_walk_tree", fake_walk)

    pages = storage.list_pages()
    assert [p.path for p in pages] == ["real.md"]


# -- regression tests for round-39 audit findings -------------------------


def _make_zero_commit_history_file(storage: LocalFileStorage, rel_path: str) -> None:
    """Constructs-and-immediately-closes a real `SimpleRCS` at the exact
    `.srcs` path a page's history would live at, WITHOUT ever calling
    `.commit()` -- leaving a real, on-disk `.srcs` file with a valid v2
    header but zero commits. This is not a contrived state: SimpleRCS's
    own constructor creates the file as a side effect of merely opening a
    not-yet-existing path (see `_remove_stray_zero_commit_history_file`'s
    own docstring), and it can also arrive pre-formed via this module's
    own "friendly to Dropbox/JuiceFS sync" design goal."""
    history_path = storage._history_fs_path(rel_path)
    history_path.parent.mkdir(parents=True, exist_ok=True)
    rcs = SimpleRCS(str(history_path))
    rcs.stream.close()


def test_write_page_if_none_match_star_is_rejected_when_srcs_exists_with_zero_commits(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed HIGH round-39 audit finding:
    write_page()'s current_version resolution used to check
    `not history_exists`, not `not existing` (whether `rcs.log(limit=1)`
    actually returned any commits) -- so a page whose `.srcs` file exists
    on disk but has zero commits (see `_make_zero_commit_history_file`
    above) got `current_version=None` instead of `""` (what
    read_page()/GET actually report for this exact state). A client's
    create-only `If-None-Match: *` was then trivially "satisfied" against
    `None` ("no representation exists"), silently overwriting the page's
    real, live content instead of 412ing."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "foo.md").write_text("original content\n")
    _make_zero_commit_history_file(storage, "foo.md")

    assert storage.read_page("foo.md").version == ""

    with pytest.raises(PageConflictError):
        storage.write_page("foo.md", "OVERWRITTEN\n", author="alice", if_none_match="*")

    assert storage.read_page("foo.md").content == "original content\n"


def test_write_page_if_match_empty_etag_succeeds_when_srcs_exists_with_zero_commits(
    storage: LocalFileStorage,
) -> None:
    """Companion to the test above: the mirror-image failure -- a client
    faithfully echoing the page's own real `""` ETag must succeed, not be
    wrongly rejected with 412 (`_if_match_satisfied` unconditionally
    returns False whenever `current_version` is `None`, which is exactly
    what the pre-fix code computed for this state)."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "foo.md").write_text("original content\n")
    _make_zero_commit_history_file(storage, "foo.md")

    page = storage.read_page("foo.md")
    assert page.version == ""

    written = storage.write_page("foo.md", "legit update\n", author="alice", if_match=page.version)
    assert written.content == "legit update\n"


def test_delete_page_if_match_empty_etag_succeeds_when_srcs_exists_with_zero_commits(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed MEDIUM round-39 audit finding: the
    identical structural bug as write_page()'s (see the two tests above),
    reproduced against delete_page()'s own precondition gate -- a client's
    legitimate `If-Match: ""` (the page's own real, current ETag) used to
    be wrongly rejected with 412 for a page whose `.srcs` file exists on
    disk with zero commits, instead of succeeding."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "foo.md").write_text("original content\n")
    _make_zero_commit_history_file(storage, "foo.md")

    page = storage.read_page("foo.md")
    assert page.version == ""

    storage.delete_page("foo.md", author="alice", if_match=page.version)

    assert not storage.page_exists("foo.md")


def test_write_page_with_no_preconditions_still_works_when_srcs_exists_with_zero_commits(
    storage: LocalFileStorage,
) -> None:
    """Regression guard: the fix above must not affect the common,
    unconditional (no If-Match/If-None-Match) write path for this same
    zero-commit-history state -- it already worked before this fix (the
    bug was specific to precondition evaluation), and must keep working
    afterward."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "foo.md").write_text("original content\n")
    _make_zero_commit_history_file(storage, "foo.md")

    written = storage.write_page("foo.md", "updated, no preconditions\n", author="alice")
    assert written.content == "updated, no preconditions\n"


def test_write_page_created_flag_is_accurate_and_race_free_for_concurrent_unconditional_writes(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed MEDIUM round-39 audit finding:
    routers/pages.py's PUT /pages/{path} handler used to derive
    created-vs-updated via a SEPARATE `storage.page_exists(path)` call
    made BEFORE `storage.write_page(...)` -- two independent, non-atomic
    calls -- so two concurrent unconditional writes to the same brand-new
    path could both observe "doesn't exist yet" and both get told
    `created=True`, even though the second one, in reality, silently
    overwrote the first's freshly-created page. `write_page()` now
    computes and returns this itself (`PageContent.created`), from the
    SAME atomic, under-the-lock existence check it already needed for its
    own precondition/version logic -- verified here that exactly ONE of
    two racing writers gets `created=True`, never both, never zero."""
    barrier = threading.Barrier(2)
    results: dict[str, bool] = {}

    def write_racer(name: str) -> None:
        barrier.wait()
        page = storage.write_page("race.md", f"content from {name}\n", author=name)
        results[name] = page.created

    t1 = threading.Thread(target=write_racer, args=("A",))
    t2 = threading.Thread(target=write_racer, args=("B",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert sorted(results.values()) == [False, True], results


def test_write_page_created_is_true_for_a_genuinely_new_page(storage: LocalFileStorage) -> None:
    page = storage.write_page("new.md", "hello\n", author="alice")
    assert page.created is True


def test_write_page_created_is_false_for_an_ordinary_update(storage: LocalFileStorage) -> None:
    storage.write_page("existing.md", "v1\n", author="alice")
    page = storage.write_page("existing.md", "v2\n", author="alice")
    assert page.created is False


def test_write_page_created_is_true_for_a_page_recreated_after_deletion(storage: LocalFileStorage) -> None:
    # A page's .srcs history survives its own deletion (a tombstone
    # commit, not a removed file -- see delete_page's own docstring), so
    # "created" here deliberately tracks the LIVE file's existence, not
    # whether this page has ever had ANY history at all -- recreating a
    # previously-deleted page is still a genuine "create" from the live
    # resource's point of view, matching what this route's PRE-fix
    # storage.page_exists(path) check already reported for this exact
    # case.
    storage.write_page("gone.md", "v1\n", author="alice")
    storage.delete_page("gone.md", author="alice")

    page = storage.write_page("gone.md", "v2, recreated\n", author="alice")
    assert page.created is True


# -- regression tests for round-40 audit findings -------------------------


def test_write_page_rejects_a_srcs_suffixed_segment_preventively(storage: LocalFileStorage) -> None:
    """Regression test for a confirmed HIGH round-40 audit finding:
    _history_fs_path() always appends the literal ".srcs" suffix to a
    page's full rel_path -- so an ordinary, non-colliding-in-the-LIVE-tree
    page literally named "X.md.srcs/anything.md" needs
    ".srcs/X.md.srcs/anything.md.srcs" to exist, meaning ".srcs/X.md.srcs/"
    itself must be a DIRECTORY -- the EXACT flat file "X.md"'s own history
    already occupies (or would occupy). With no auth in this POC, any
    client could squat "X.md.srcs/anything.md" to PERMANENTLY block "X.md"
    from ever being created, since delete_page() never removes .srcs
    history (soft-delete/tombstone), so deleting the squatter doesn't free
    the directory it created. Fixed preventively: a page path with any
    segment ending in ".srcs" is rejected outright, before it can ever
    create the hazardous directory in the first place."""
    with pytest.raises(InvalidPagePathError):
        storage.write_page("meeting-notes.md.srcs/x.md", "squat", author="alice")

    # The real page must be completely unaffected -- no permanent
    # denial-of-service, since the squat was never allowed to happen.
    page = storage.write_page("meeting-notes.md", "hello", author="alice")
    assert page.content == "hello\n"


def test_write_page_rejects_a_srcs_suffixed_segment_even_deeply_nested(storage: LocalFileStorage) -> None:
    with pytest.raises(InvalidPagePathError):
        storage.write_page("a/b/c.md.srcs/d.md", "squat", author="alice")


def test_delete_page_also_rejects_a_srcs_suffixed_segment_preventively(storage: LocalFileStorage) -> None:
    # The preventive check applies to delete_page() too (a page that was
    # never successfully writable via the API can't be deleted either) --
    # regression guard, not expected to be reachable in practice since
    # write_page() already refuses to ever create such a page.
    #
    # `InvalidPagePathError` ALONE -- found auditing this in round 47. This
    # used to accept `(InvalidPagePathError, PageNotFoundError)`, and the
    # page does not exist, so deleting the preventive check outright still
    # satisfied the test: `PageNotFoundError` is exactly what the
    # unguarded path raises. It named the check it was guarding and then
    # accepted its absence. The distinction is the whole point of a
    # PREVENTIVE check -- it must refuse the shape before it ever asks
    # whether the file is there.
    with pytest.raises(InvalidPagePathError):
        storage.delete_page("meeting-notes.md.srcs/x.md", author="alice")


def test_write_page_ordinary_srcs_containing_names_are_still_allowed(storage: LocalFileStorage) -> None:
    # Regression guard: the preventive check is scoped to a segment that
    # ENDS with the literal ".srcs" suffix -- an ordinary page name that
    # merely CONTAINS "srcs" as a substring (not as a trailing suffix)
    # must be completely unaffected.
    page = storage.write_page("srcstalk.md", "hello\n", author="alice")
    assert page.content == "hello\n"
    page2 = storage.write_page("my-srcs-notes.md", "hello\n", author="alice")
    assert page2.content == "hello\n"
    page3 = storage.write_page("folder/my.srcs.md", "hello\n", author="alice")
    assert page3.content == "hello\n"


def test_write_page_history_directory_collision_from_an_externally_placed_file_is_a_clean_400(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the REACTIVE half of the round-40 fix: a
    collision that arrives via a route the preventive check doesn't cover
    (a directory placed directly on disk, bypassing write_page() entirely
    -- this module's own docstring already treats this as a first-class
    scenario) must still be rejected with a clean, clearly-worded
    InvalidPagePathError, not a confusing generic "filesystem rejected
    this path" or an uncaught crash."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / storage.history_dirname / "meeting-notes.md.srcs").mkdir(parents=True, exist_ok=True)
    (storage.root / storage.history_dirname / "meeting-notes.md.srcs" / "x.md.srcs").write_text("externally placed")

    with pytest.raises(InvalidPagePathError, match="history"):
        storage.write_page("meeting-notes.md", "hello", author="alice")


# -- regression tests for a confirmed MEDIUM round-41 audit finding:
# get_backlinks()/get_link_graph() read EVERY page's full content into
# memory simultaneously (page_content: dict[str, str | None]), with no
# aggregate budget -- only schemas.py's PER-WRITE ~20MB cap. Enough
# distinct near-cap pages (an entirely ordinary sequence of otherwise-valid
# PUT requests, no exploit needed, and this is a POC with no auth per
# GPC-188) could force a single request to buffer an unbounded amount of
# memory. Fixed via `_MAX_AGGREGATE_SCAN_BYTES` (storage/local.py) --
# _read_page_content_within_aggregate_budget() -- shared by both methods.


def test_get_link_graph_respects_the_aggregate_scan_budget(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import moziwiki.storage.local as local_module

    storage.root.mkdir(parents=True, exist_ok=True)
    # "a.md" is exactly `budget` bytes -- reading it exhausts the budget,
    # so "b.md"/"c.md" (sorted after it, per list_page_paths()'s own
    # alphabetical ordering) must be skipped as link SOURCES, but still
    # appear as graph NODES (the same treatment an unreadable-but-existing
    # page already gets, for the same reason -- see this method's own
    # extensive pre-existing comment on `str | None`).
    a_content = "See [[b]]"
    (storage.root / "a.md").write_text(a_content)
    (storage.root / "b.md").write_text("See [[c]]")
    (storage.root / "c.md").write_text("See [[a]]")
    monkeypatch.setattr(local_module, "_MAX_AGGREGATE_SCAN_BYTES", len(a_content.encode("utf-8")))

    with caplog.at_level("ERROR"):
        graph = storage.get_link_graph()

    assert graph.nodes == ["a.md", "b.md", "c.md"]  # all three still valid nodes
    edge_pairs = {(e.source, e.target) for e in graph.edges}
    assert ("a.md", "b.md") in edge_pairs  # a.md was within budget -- scanned normally
    # b.md/c.md were over budget -- their own [[links]] were never scanned,
    # so neither contributes an outgoing edge.
    assert not any(source in ("b.md", "c.md") for source, _target in edge_pairs)
    assert any(
        "aggregate content-scan budget" in record.message and "2 page(s)" in record.message for record in caplog.records
    )


def test_get_backlinks_respects_the_aggregate_scan_budget(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import moziwiki.storage.local as local_module

    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "target.md").write_text("the page backlinks are requested for")
    a_content = "See [[target]]"
    (storage.root / "a.md").write_text(a_content)  # within budget -- must be scanned
    (storage.root / "b.md").write_text("See [[target]]")  # over budget -- must be skipped
    monkeypatch.setattr(local_module, "_MAX_AGGREGATE_SCAN_BYTES", len(a_content.encode("utf-8")))

    with caplog.at_level("ERROR"):
        backlinks = storage.get_backlinks("target.md")

    assert backlinks == ["a.md"]  # b.md's own [[target]] link was never scanned
    assert any(
        "aggregate content-scan budget" in record.message and "1 page(s)" in record.message for record in caplog.records
    )


def test_get_link_graph_and_get_backlinks_never_scan_content_beyond_the_default_budget(
    storage: LocalFileStorage,
) -> None:
    # Sanity check for the DEFAULT (unmodified) `_MAX_AGGREGATE_SCAN_BYTES`
    # -- an ordinary, small test fixture must be completely unaffected by
    # this fix; only a corpus specifically inflated well past normal use
    # (the two tests above, which monkeypatch the constant down to make
    # that practical to test without actually writing hundreds of
    # megabytes) should ever trip it.
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a.md").write_text("See [[b]]")
    (storage.root / "b.md").write_text("See [[a]]")

    graph = storage.get_link_graph()
    edge_pairs = {(e.source, e.target) for e in graph.edges}
    assert edge_pairs == {("a.md", "b.md"), ("b.md", "a.md")}
    assert storage.get_backlinks("a.md") == ["b.md"]


def test_aggregate_scan_budget_bounds_a_single_oversized_file_not_just_the_running_total(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed MEDIUM round-43 audit finding: the
    round-41 aggregate-scan-budget check only ever compared the RUNNING
    TOTAL of previous reads (`total_bytes_read`) against the budget --
    nothing bounded the size of an individual read itself. A single
    oversized page file (this module's own docstring already treats a
    page placed directly on disk, bypassing write_page()'s ~20MB
    per-write cap entirely, as a first-class scenario) could defeat the
    WHOLE aggregate budget in one shot: even as the very FIRST page
    scanned (`total_bytes_read == 0`, comfortably "within budget" by the
    old check's own math), an arbitrarily large file was still read into
    memory WHOLE before the budget check ever got a chance to object --
    the exact unbounded-memory outcome this budget exists to prevent,
    just triggered by ONE file instead of many near-cap ones. Fixed by
    checking the file's own SIZE (via stat(), before ever calling
    read_text()) against the remaining budget."""
    storage.root.mkdir(parents=True, exist_ok=True)
    huge_content = "x" * 5000
    (storage.root / "huge.md").write_text(huge_content)
    (storage.root / "normal.md").write_text("See [[huge]]")

    import moziwiki.storage.local as local_module

    monkeypatch.setattr(local_module, "_MAX_AGGREGATE_SCAN_BYTES", 1000)  # smaller than huge.md alone

    # huge.md is the FIRST page a fresh scan would reach (alphabetically
    # first) -- total_bytes_read starts at 0, so the OLD (buggy) check
    # would have let this read proceed in full regardless of the file's
    # own size.
    content, total_after, was_budget_drop = storage._read_page_content_within_aggregate_budget("huge.md", 0)
    assert content is None
    assert was_budget_drop is True
    assert total_after == 0  # unchanged -- huge.md's content was never actually read into memory

    # End-to-end: huge.md is skipped as a link SOURCE (its own size alone
    # exceeds budget), but stays a valid resolution TARGET for other
    # pages' links to it, matching every other budget-drop case's
    # existing degrade-gracefully behavior.
    assert storage.get_backlinks("huge.md") == ["normal.md"]


# -- regression tests for a confirmed MEDIUM round-42 audit finding -------


@pytest.mark.parametrize(
    "bad_char",
    ["‮", "‪", "⁦", " ", " ", "\x85"],
    ids=["RLO", "LRE", "LRI", "LINE-SEP", "PARA-SEP", "NEL"],
)
def test_page_path_rejects_unicode_bidi_and_line_break_codepoints(storage: LocalFileStorage, bad_char: str) -> None:
    """Regression test for a confirmed MEDIUM round-42 audit finding:
    _normalize_rel_path()'s own control-character gate used to be an
    independent inline copy of the exact same (pre-round-42, ASCII-only)
    check `config._has_control_character()` had -- so it missed Unicode
    NEL/LINE SEPARATOR/PARAGRAPH SEPARATOR and the bidi-override/isolate
    control block exactly like that function did, until an auditor
    widened both. RLO (U+202E) specifically is the "Trojan Source"/
    CVE-2021-42574 filename-spoofing primitive: it reverses the VISUAL
    rendering of everything after it with no change to the real bytes,
    letting an unauthenticated client (no auth in this POC, GPC-188)
    construct a page path that displays completely differently from its
    real name in every bidi-aware surface this app renders it in
    (`html.escape()` alone, used throughout routers/views.py/templates.py,
    neutralizes markup injection but not bidi reordering) -- durably,
    since there's no page-rename operation and `.srcs` history is never
    deleted even by delete_page(). This method now imports and calls
    `config._has_control_character()` directly instead of keeping its own
    independently-drifting copy -- see that function's own updated
    docstring."""
    with pytest.raises(InvalidPagePathError, match="control character"):
        storage.write_page("notes/evil" + bad_char + "pwned.md", "hello", author="alice")


def test_page_path_with_ordinary_unicode_text_is_still_accepted(storage: LocalFileStorage) -> None:
    """Regression guard for the fix above: ordinary Korean page names (this
    deployment's own real-world content, per the futureworklab.co.kr
    domain cited throughout this codebase) must be completely unaffected."""
    page = storage.write_page("위키/문서.md", "hello\n", author="alice")
    assert page.content == "hello\n"


# --- no-op writes (a write whose content already matches HEAD) -----------
#
# SimpleRCS.commit() has no same-content check of its own: it always appends
# a new HEAD block and always bumps the version, even when the reverse delta
# it computes for the old one is empty. The guard for that lives in
# write_page(); these pin its edges.


def test_rewriting_identical_content_creates_no_new_version(storage: LocalFileStorage) -> None:
    first = storage.write_page("hello.md", "same\n", author="alice", message="first")
    again = storage.write_page("hello.md", "same\n", author="bob", message="second")

    assert again.version == first.version == "1.0"
    # The unchanged write must not overwrite the real edit's authorship
    # either -- it reports the version that IS current, not the caller who
    # happened to re-send it.
    assert again.author == "alice"
    assert again.message == "first"
    assert len(storage.get_history("hello.md")) == 1


def test_rewriting_identical_content_keeps_it_out_of_recent_changes(storage: LocalFileStorage) -> None:
    """The reason the guard exists at all: get_recent_changes() has no index
    to filter phantom versions out of (docs/SPEC.md §4.3), so anything
    write_page() commits lands in the wiki-wide activity feed a human
    reads."""
    storage.write_page("a.md", "a\n", author="alice")
    storage.write_page("b.md", "b\n", author="alice")
    before = [(p.path, p.version) for p in storage.get_recent_changes()]

    storage.write_page("a.md", "a\n", author="bob")

    assert [(p.path, p.version) for p in storage.get_recent_changes()] == before


def test_rewrite_differing_only_in_trailing_newline_is_also_a_no_op(storage: LocalFileStorage) -> None:
    """SimpleRCS.commit() appends a trailing newline to non-empty text, so
    "same" and "same\\n" are the same stored content. Comparing the caller's
    raw input against HEAD would miss this -- and it's the most common
    no-op shape there is, since a client's editor or JSON layer routinely
    strips the trailing newline off a body it otherwise round-trips
    unchanged."""
    first = storage.write_page("hello.md", "same\n", author="alice")
    again = storage.write_page("hello.md", "same", author="alice")

    assert again.version == first.version == "1.0"
    assert again.content == "same\n"
    assert len(storage.get_history("hello.md")) == 1


def test_genuinely_changed_content_still_commits(storage: LocalFileStorage) -> None:
    storage.write_page("hello.md", "v1\n", author="alice")
    changed = storage.write_page("hello.md", "v2\n", author="alice")

    assert changed.version == "1.1"
    assert changed.content == "v2\n"
    assert len(storage.get_history("hello.md")) == 2


def test_a_write_over_a_live_file_that_drifted_from_history_repairs_it_and_records_the_drift(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """The live .md file and the stored version can disagree -- a page
    edited directly on disk (Obsidian, Dropbox/JuiceFS sync, per
    LocalFileStorage's own module docstring) drifts without touching
    history. read_page() serves the .md file, not SimpleRCS.checkout(), so
    a write that returned early without writing the file would report
    success and then hand the drifted content back on the next read: a
    silently dropped write, not a skipped one. That part is unchanged.

    What changed: the drifted content is now CAPTURED as its own version
    before the caller's write is applied, instead of being discarded. This
    test previously asserted the discarding behaviour (`version == "1.0"`,
    one history entry) -- the out-of-band edit vanished with no trace, and
    the only reason this specific case looked harmless is that the caller
    happened to be writing back exactly what history already had. Write
    something *different* over a drifted page and the old behaviour folded
    the two edits into one commit attributed to whoever hit Save (see
    test_a_write_over_an_externally_edited_page_does_not_attribute_it_to_the_writer).
    """
    storage.write_page("hello.md", "stored\n", author="alice")
    page_path = tmp_path / "wiki" / "hello.md"
    page_path.write_text("drifted on disk\n", encoding="utf-8")

    written = storage.write_page("hello.md", "stored\n", author="bob")

    # 1.0 stored -> 1.1 the captured drift -> 1.2 bob's revert back to it
    assert written.version == "1.2"
    history = storage.get_history("hello.md")
    assert len(history) == 3
    assert storage.get_version("hello.md", history[1].version).content == "drifted on disk\n"
    # the live file is still repaired to what the caller actually wrote
    assert page_path.read_text(encoding="utf-8") == "stored\n"
    assert storage.read_page("hello.md").content == "stored\n"


def test_a_write_over_an_externally_edited_page_does_not_attribute_it_to_the_writer(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """The core of the out-of-band-edit fix, in the shape it actually
    happens: someone edits a page in Obsidian (the vault is a plain
    directory of .md files -- that is the whole storage design), then
    someone else edits the same page through the API.

    Before, the Obsidian edit had no version of its own: write_page()
    committed the API author's content straight on top of a HEAD that no
    longer matched the disk, so history showed ONE commit, by the API
    author, whose diff against its parent contained BOTH edits mixed
    together, and the intermediate state was recoverable from nowhere.
    """
    storage.write_page("notes.md", "first line\n", author="alice")
    page_path = tmp_path / "wiki" / "notes.md"
    page_path.write_text("first line\nadded in obsidian\n", encoding="utf-8")

    written = storage.write_page("notes.md", "first line\nadded in obsidian\nadded via api\n", author="bob")

    history = storage.get_history("notes.md")
    assert len(history) == 3, "the Obsidian edit must be a version of its own, not folded into bob's"
    assert written.version == "1.2"
    assert written.author == "bob"

    captured = history[1]
    assert storage.get_version("notes.md", captured.version).content == "first line\nadded in obsidian\n"
    assert captured.author != "bob", "bob did not make the Obsidian edit and must not be credited with it"
    assert captured.author == "(external edit)"
    assert captured.message == "[external edit]"


def test_an_externally_edited_page_is_captured_before_it_is_deleted(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """delete_page() unlinks the live file, so an uncaptured out-of-band
    edit isn't merely mis-attributed there -- it is the only copy of that
    content and it is about to be destroyed. The soft-delete's whole
    promise ("nothing in a reverse-delta history is silently destroyed",
    module docstring) requires capturing it first."""
    storage.write_page("doomed.md", "original\n", author="alice")
    page_path = tmp_path / "wiki" / "doomed.md"
    page_path.write_text("edited in obsidian, never saved via the api\n", encoding="utf-8")

    storage.delete_page("doomed.md", author="bob")

    history = storage.get_history("doomed.md")
    # 1.0 original -> 1.1 the captured drift -> 1.2 tombstone
    assert len(history) == 3
    recovered = storage.get_version("doomed.md", history[1].version)
    assert recovered.content == "edited in obsidian, never saved via the api\n"
    assert history[1].author == "(external edit)"


def test_a_write_to_an_undrifted_page_captures_nothing(storage: LocalFileStorage) -> None:
    """Guard for the fix above: capture must fire only on a live file that
    genuinely disagrees with HEAD. An ordinary edit-through-the-API cycle
    -- by far the common path -- must still produce exactly one version per
    write, with no phantom '(external edit)' commits polluting
    get_history()/get_recent_changes()."""
    storage.write_page("plain.md", "one\n", author="alice")
    storage.write_page("plain.md", "two\n", author="alice")
    storage.write_page("plain.md", "three\n", author="alice")

    history = storage.get_history("plain.md")
    assert len(history) == 3
    assert [entry.author for entry in history] == ["alice", "alice", "alice"]


def test_a_disk_placed_file_without_a_trailing_newline_is_not_captured_twice(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """SimpleRCS appends a trailing newline to everything it commits, so a
    file written by an outside tool without one does NOT compare equal to
    HEAD as checkout() returns it. Comparing raw would mark such a page
    'drifted' on every single write forever, each one committing a capture
    whose diff against its parent is empty -- exactly the phantom-version
    pollution of the recent-changes feed the no-op guard exists to
    prevent."""
    page_path = tmp_path / "wiki" / "no-eol.md"
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text("no trailing newline", encoding="utf-8")

    # first write captures the disk content (1.0), then commits alice's (1.1)
    storage.write_page("no-eol.md", "alice's edit\n", author="alice")
    assert len(storage.get_history("no-eol.md")) == 2

    # the live file now carries SimpleRCS's normalized EOL; subsequent
    # writes must see no drift at all
    storage.write_page("no-eol.md", "alice's second edit\n", author="alice")
    history = storage.get_history("no-eol.md")
    assert len(history) == 3
    assert [entry.author for entry in history[:2]] == ["alice", "alice"]


def test_a_zero_commit_history_file_does_not_lose_the_live_content(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """A `.srcs` file can exist with a valid v2 header and zero commits --
    SimpleRCS's own constructor produces exactly that, and this class
    documents that state surviving on disk. The seed branch used to be
    gated on `not history_exists`, which is True-negative here: the file
    exists, so the seed was skipped, and the commit below it fell into
    SimpleRCS's "First Commit Case" anyway -- destroying the live content
    with no trace, the exact bug seeding exists to prevent."""
    page_path = tmp_path / "wiki" / "headerless.md"
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text("content that must survive\n", encoding="utf-8")
    history_path = tmp_path / "wiki" / ".srcs" / "headerless.md.srcs"
    history_path.parent.mkdir(parents=True, exist_ok=True)
    # a real zero-commit history file, produced the way SimpleRCS itself
    # produces one: by merely opening a path that doesn't exist yet
    LocalFileStorage._close(SimpleRCS(str(history_path)), "headerless.md")
    assert history_path.exists()
    assert storage.get_history("headerless.md") == []

    storage.write_page("headerless.md", "replaced\n", author="alice")

    history = storage.get_history("headerless.md")
    assert len(history) == 2, "the pre-existing live content must not be destroyed by the first write"
    assert storage.get_version("headerless.md", history[-1].version).content == "content that must survive\n"


def test_no_op_write_with_a_stale_if_match_is_still_a_conflict(storage: LocalFileStorage) -> None:
    """Preconditions are about the version the client believed it was
    writing against, not about whether the bytes turned out to differ -- a
    stale If-Match must not quietly "succeed" just because there happened
    to be nothing to write."""
    storage.write_page("hello.md", "same\n", author="alice")
    storage.write_page("hello.md", "changed\n", author="alice")

    with pytest.raises(PageConflictError):
        storage.write_page("hello.md", "changed\n", author="bob", if_match="1.0")


def test_no_op_write_with_create_only_precondition_is_still_a_conflict(storage: LocalFileStorage) -> None:
    storage.write_page("hello.md", "same\n", author="alice")

    with pytest.raises(PageConflictError):
        storage.write_page("hello.md", "same\n", author="bob", if_none_match="*")


def test_writing_a_disk_placed_page_unchanged_seeds_it_once_and_stops(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """A page synced in from disk with no .srcs yet gets its pre-existing
    content seeded as a real first version. A caller that then writes that
    same content back must not turn that into TWO versions -- and the
    version reported must be the seed commit's, not the `""` this page's
    current_version was before the seed ran."""
    page_path = tmp_path / "wiki" / "synced.md"
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text("from dropbox\n", encoding="utf-8")

    written = storage.write_page("synced.md", "from dropbox\n", author="alice")

    assert written.version == "1.0"
    assert written.created is False
    assert len(storage.get_history("synced.md")) == 1
    assert storage.get_version("synced.md", "1.0").content == "from dropbox\n"


def test_writing_a_disk_placed_page_with_changes_still_seeds_then_commits(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """The guard must not swallow the real edit on the seed path: the
    pre-existing content is preserved as 1.0 and the caller's new content
    lands as 1.1."""
    page_path = tmp_path / "wiki" / "synced.md"
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text("from dropbox\n", encoding="utf-8")

    written = storage.write_page("synced.md", "edited\n", author="alice")

    assert written.version == "1.1"
    assert storage.get_version("synced.md", "1.0").content == "from dropbox\n"
    assert storage.get_version("synced.md", "1.1").content == "edited\n"


def test_recreating_a_deleted_page_with_its_old_content_still_commits(storage: LocalFileStorage) -> None:
    """delete_page() leaves a tombstone commit whose content is empty, so
    HEAD after a delete does not match the page's pre-delete content --
    recreating it is a real change and must produce a real version."""
    storage.write_page("hello.md", "back\n", author="alice")
    storage.delete_page("hello.md", author="alice")

    recreated = storage.write_page("hello.md", "back\n", author="alice")

    assert recreated.created is True
    assert recreated.content == "back\n"
    assert storage.read_page("hello.md").content == "back\n"


# --- frontmatter aliases (docs/SPEC.md §8) --------------------------------
#
# Obsidian opens `[[System Overview]]` on a page whose file is
# `System-Overview.md` when that page declares the alias. Before this,
# the same link rendered as a red "not created yet" link on the web --
# the one place the two deliberately diverged.


def _alias_wiki(storage: LocalFileStorage) -> None:
    storage.write_page(
        "System-Overview.md",
        '---\naliases: ["System Overview", "시스템 개요"]\n---\n# Overview\n',
        author="alice",
    )
    storage.write_page("Intro.md", "Read [[System Overview]].\n", author="alice")
    storage.write_page("Korean.md", "Read [[시스템 개요]].\n", author="alice")
    storage.write_page("ByFilename.md", "Read [[System-Overview.md]].\n", author="alice")


def test_backlinks_include_pages_linking_by_alias(storage: LocalFileStorage):
    """Regression guard for a bug the unit tests missed and an end-to-end
    check caught: `get_backlinks()` excludes its own target page from the
    content it reads (it scans the OTHER pages as link sources), but the
    target is exactly the page whose `aliases:` decide whether an
    alias-form link elsewhere points at it. The alias index had a hole
    precisely where it mattered, and this returned []."""
    _alias_wiki(storage)

    assert storage.get_backlinks("System-Overview.md") == ["ByFilename.md", "Intro.md", "Korean.md"]


def test_backlinks_of_a_never_created_page_still_work_with_aliases(storage: LocalFileStorage):
    """Asking for a not-yet-created page's backlinks is supported, and the
    alias lookup must not turn its unreadable content into a failure."""
    storage.write_page("Intro.md", "Read [[Ghost]].\n", author="alice")

    assert storage.get_backlinks("Ghost.md") == ["Intro.md"]


def test_link_graph_resolves_alias_links_to_real_edges(storage: LocalFileStorage):
    _alias_wiki(storage)

    graph = storage.get_link_graph()

    assert graph.unresolved == []
    assert sorted((e.source, e.target) for e in graph.edges) == [
        ("ByFilename.md", "System-Overview.md"),
        ("Intro.md", "System-Overview.md"),
        ("Korean.md", "System-Overview.md"),
    ]


def test_link_graph_still_reports_genuinely_missing_pages(storage: LocalFileStorage):
    """The alias fallback must not swallow real link damage -- `unresolved`
    is the check the linkBrain import used to find its 550 red links."""
    storage.write_page("A.md", '---\naliases: ["Alpha"]\n---\nx\n', author="alice")
    storage.write_page("B.md", "See [[Alpha]] and [[Nothing]].\n", author="alice")

    assert storage.get_link_graph().unresolved == ["Nothing.md"]


def test_a_real_filename_beats_another_pages_alias(storage: LocalFileStorage):
    """Declaring an alias must not hijack links that already point at a real
    page of that name."""
    storage.write_page("Target.md", "real\n", author="alice")
    storage.write_page("Impostor.md", '---\naliases: ["Target"]\n---\nx\n', author="alice")
    storage.write_page("Link.md", "See [[Target]].\n", author="alice")

    assert storage.get_backlinks("Target.md") == ["Link.md"]
    assert storage.get_backlinks("Impostor.md") == []


def test_alias_index_covers_every_page_and_is_built_once(storage: LocalFileStorage, monkeypatch):
    """Two properties in one place because they share a fixture: the storage
    `alias_index()` thunk sees the whole wiki, and it memoizes -- a page with
    many unresolved links must not re-scan the wiki once per link."""
    _alias_wiki(storage)
    builds = []
    real = markup.build_alias_index
    monkeypatch.setattr(
        markup,
        "build_alias_index",
        lambda pages: (builds.append(1), real(pages))[1],
    )

    thunk = storage.alias_index()
    assert builds == [], "constructing the thunk must not read anything"

    assert thunk()["System Overview"] == ["System-Overview.md"]
    assert thunk()["시스템 개요"] == ["System-Overview.md"]
    assert builds == [1], "repeated calls within one request must reuse the first build"


def test_alias_index_skips_pages_it_cannot_read(storage: LocalFileStorage, tmp_path: Path):
    """One unreadable page must not turn every alias in the wiki into a red
    link -- it simply declares no aliases."""
    storage.write_page("Good.md", '---\naliases: ["Alias"]\n---\nx\n', author="alice")
    (tmp_path / "wiki" / "broken.md").write_bytes(b"\xff\xfe not utf-8")

    assert storage.alias_index()() == {"Alias": ["Good.md"]}


# --- search / unresolved_links (lifted out of the MCP layer) --------------
#
# Both used to live in moziwiki/mcp_server.py, which meant an AI agent could
# search this wiki and a human with a browser could not. They belong here,
# where the HTML views, the JSON API and the MCP tools all reach them.


def test_search_matches_body_and_path(storage: LocalFileStorage):
    storage.write_page("Architecture.md", "# Arch\n\nThe scheduler runs nightly.\n", author="a")
    storage.write_page("Scheduler.md", "# Scheduler\n\nUnrelated body.\n", author="a")

    by_body = storage.search("nightly")
    assert [h.path for h in by_body] == ["Architecture.md"]
    assert by_body[0].lines == ("The scheduler runs nightly.",)

    assert sorted(h.path for h in storage.search("scheduler")) == ["Architecture.md", "Scheduler.md"]


@pytest.mark.parametrize("query", ["distributed tracing", "DISTRIBUTED TRACING", "DiStRiBuTeD tracing"])
def test_search_is_case_insensitive(storage: LocalFileStorage, query: str):
    storage.write_page("a.md", "Distributed Tracing\n", author="a")

    assert [h.path for h in storage.search(query)] == ["a.md"]


def test_search_stops_at_the_limit(storage: LocalFileStorage):
    for i in range(5):
        storage.write_page(f"p{i}.md", "needle\n", author="a")

    assert len(storage.search("needle", limit=3)) == 3


def test_search_caps_the_lines_kept_per_page(storage: LocalFileStorage):
    """A page mentioning the query on 400 lines must not return 400 lines --
    the largest consumer is an agent deciding what to open next."""
    storage.write_page("a.md", "needle\n" * 400, author="a")

    assert len(storage.search("needle")[0].lines) == 5
    assert len(storage.search("needle", context_lines=2)[0].lines) == 2


@pytest.mark.parametrize("query", ["", "   ", "\n\t"])
def test_search_answers_a_blank_query_with_nothing(storage: LocalFileStorage, query: str):
    """Not an exception: `[]` is the right contract for a library call, and
    it's what lets the HTML view render its "type something" empty state
    without special-casing. The HTTP layer turns a blank `q` into a 422 and
    the MCP tool raises -- each is right for its own audience."""
    storage.write_page("a.md", "anything\n", author="a")

    assert storage.search(query) == []


def test_search_reports_an_unreadable_page_whose_name_matched(storage: LocalFileStorage, tmp_path: Path):
    """Failing the whole search over one bad file leaves the searcher with
    nothing; silently dropping the page leaves them unable to learn why it
    isn't there."""
    storage.write_page("good-needle.md", "x\n", author="a")
    (tmp_path / "wiki" / "broken-needle.md").write_bytes(b"\xff\xfe")

    hits = {h.path: h for h in storage.search("needle")}

    assert hits["broken-needle.md"].unreadable is True
    assert hits["broken-needle.md"].lines == ()
    assert hits["good-needle.md"].unreadable is False


def test_unresolved_links_reports_only_what_points_nowhere(storage: LocalFileStorage):
    storage.write_page("Real.md", "x\n", author="a")

    assert storage.unresolved_links("See [[Real.md]] and [[Ghost.md]].\n") == ["Ghost.md"]


def test_unresolved_links_honours_aliases(storage: LocalFileStorage):
    """Otherwise this cries wolf on every alias-form link -- and, wired into
    the editor's pre-save warning, would train authors to "fix" correct
    links into a different spelling."""
    storage.write_page("System-Overview.md", '---\naliases: ["System Overview"]\n---\nx\n', author="a")

    assert storage.unresolved_links("Read [[System Overview]].\n") == []


def test_unresolved_links_ignores_same_document_anchors(storage: LocalFileStorage):
    assert storage.unresolved_links("Jump to [[#Overview]] or [[#^block-id]].\n") == []


def test_unresolved_links_resolves_a_self_link_when_given_the_path(storage: LocalFileStorage):
    content = "This is [[Draft.md]] linking to itself.\n"

    assert storage.unresolved_links(content, path="Draft.md") == []
    assert storage.unresolved_links(content) == ["Draft.md"]


def test_unresolved_links_normalizes_and_deduplicates(storage: LocalFileStorage):
    assert storage.unresolved_links("[[Ghost]] then [[Ghost.md]] then [[Ghost]].\n") == ["Ghost.md"]


def test_unresolved_links_writes_nothing(storage: LocalFileStorage):
    """It's a dry run. Pinning this because the obvious next 'improvement' is
    to have it create the missing pages."""
    storage.unresolved_links("[[Ghost.md]]\n", path="New.md")

    assert storage.list_page_paths() == []


# -- reconcile() sweep ----------------------------------------------------


def test_reconcile_captures_an_out_of_band_edit_nobody_wrote_over(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """The gap capture-on-write leaves: a page edited in Obsidian and then
    never written through the API again stays readable but absent from
    history and the recent-changes feed indefinitely. The sweep is the only
    thing that closes it."""
    storage.write_page("notes.md", "before\n", author="alice")
    (tmp_path / "wiki" / "notes.md").write_text("edited in obsidian\n", encoding="utf-8")

    assert len(storage.get_history("notes.md")) == 1  # the edit is invisible to history

    report = storage.reconcile()

    assert report.scanned == 1
    assert [p.path for p in report.captured] == ["notes.md"]
    assert report.captured[0].author == "(external edit)"
    assert report.captured[0].version == "1.1"
    assert report.skipped == []
    assert report.failed == []

    history = storage.get_history("notes.md")
    assert len(history) == 2
    assert storage.get_version("notes.md", "1.1").content == "edited in obsidian\n"
    # the sweep records history; it must never touch the page's content
    assert storage.read_page("notes.md").content == "edited in obsidian\n"


def test_reconcile_is_idempotent(storage: LocalFileStorage, tmp_path: Path) -> None:
    """A second sweep over an unchanged wiki must capture nothing -- if it
    didn't, running it on a schedule (or at startup) would grow a version
    per page per run forever."""
    storage.write_page("a.md", "one\n", author="alice")
    (tmp_path / "wiki" / "a.md").write_text("drifted\n", encoding="utf-8")

    first = storage.reconcile()
    second = storage.reconcile()

    assert len(first.captured) == 1
    assert second.captured == []
    assert len(storage.get_history("a.md")) == 2


def test_reconcile_over_a_clean_wiki_captures_nothing(storage: LocalFileStorage) -> None:
    for name in ("a.md", "b.md", "c.md"):
        storage.write_page(name, f"content of {name}\n", author="alice")

    report = storage.reconcile()

    assert report.scanned == 3
    assert (report.captured, report.skipped, report.failed) == ([], [], [])


def test_reconcile_seeds_a_page_that_was_only_ever_placed_on_disk(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """A page synced in or copied into the vault has no `.srcs` at all. The
    sweep must give it a real first version rather than leaving it as the
    one page in the wiki with no history."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "synced.md").write_text("from dropbox\n", encoding="utf-8")

    report = storage.reconcile()

    assert [p.path for p in report.captured] == ["synced.md"]
    assert storage.get_version("synced.md", "1.0").content == "from dropbox\n"


def test_reconcile_reports_a_non_utf8_page_as_skipped_not_in_sync(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """A live file that isn't text cannot be committed as a version -- but
    it is emphatically NOT in sync, and counting it as such would report a
    clean sweep over a page still carrying an uncapturable edit."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "binary.md").write_bytes(b"\xff\xfe not utf-8 at all")

    report = storage.reconcile()

    assert report.skipped == ["binary.md"]
    assert [info.path for info in report.captured] == []
    assert report.scanned - len(report.skipped) == 0, "it must not also be counted as in-sync"


def test_reconcile_leaves_no_stray_history_file_for_a_page_it_skipped(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Opening SimpleRCS physically creates the `.srcs` file. A sweep that
    captured nothing has no commit coming to fill it in, and a stray
    zero-commit file makes `get_history()` answer `200 []` for a page that
    has no history at all -- on every sweep, for every skipped page."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "binary.md").write_bytes(b"\xff\xfe not utf-8")

    storage.reconcile()

    assert not (tmp_path / "wiki" / ".srcs" / "binary.md.srcs").exists()


def test_reconcile_ignores_a_soft_deleted_page(storage: LocalFileStorage) -> None:
    """A page with history but no live file is soft-deleted, not drifted --
    it has nothing to capture, and re-committing its last content would
    silently resurrect it in the history feed."""
    storage.write_page("gone.md", "content\n", author="alice")
    storage.delete_page("gone.md", author="alice")
    before = len(storage.get_history("gone.md"))

    report = storage.reconcile()

    assert [info.path for info in report.captured] == []
    assert len(storage.get_history("gone.md")) == before


def test_reconcile_reports_one_bad_page_and_still_sweeps_the_rest(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """A page that can't be captured is exactly a page still at risk, so
    stopping the sweep there would leave the rest of the wiki in that state
    too."""
    storage.write_page("good.md", "one\n", author="alice")
    (tmp_path / "wiki" / "good.md").write_text("drifted\n", encoding="utf-8")

    # a page that exists and has drifted, but whose live file cannot be
    # read right now -- the case the capture rule must ABORT on rather
    # than skip, since the content is genuinely there and recoverable
    storage.write_page("bad.md", "one\n", author="alice")
    bad_page = tmp_path / "wiki" / "bad.md"
    bad_page.write_text("also drifted\n", encoding="utf-8")
    os.chmod(bad_page, 0o000)
    try:
        report = storage.reconcile()
    finally:
        os.chmod(bad_page, 0o644)  # noqa: S103

    assert [p.path for p in report.captured] == ["good.md"], "the healthy page must still be swept"
    assert [f.path for f in report.failed] == ["bad.md"]
    assert report.failed[0].reason
    # the failure must not have cost bad.md its real history
    assert len(storage.get_history("bad.md")) == 1


def test_reconcile_does_not_credit_the_caller_for_edits_they_did_not_make(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """The sweep takes no author at all, deliberately: whoever triggers it
    is not the author of any edit it records."""
    storage.write_page("p.md", "one\n", author="alice")
    (tmp_path / "wiki" / "p.md").write_text("someone else's edit\n", encoding="utf-8")

    storage.reconcile()

    assert storage.get_history("p.md")[0].author == "(external edit)"


# -- move_page() ----------------------------------------------------------


def test_move_page_carries_the_history_and_continues_its_numbering(storage: LocalFileStorage) -> None:
    """A page's history belongs to the PAGE, not to the path it happens to
    sit at. Without this, renaming means starting over at version 1 with
    the old history orphaned under a name nothing points to -- and renaming
    is not exotic on a wiki whose pages are files in a folder people tidy."""
    storage.write_page("Old-Name.md", "v1\n", author="mingi", message="draft")
    storage.write_page("Old-Name.md", "v2\n", author="mingi", message="expand")

    result = storage.move_page("Old-Name.md", "docs/New-Name.md", author="mingi")

    assert result.path == "docs/New-Name.md"
    assert result.version == "1.1"
    assert storage.read_page("docs/New-Name.md").content == "v2\n"
    assert [(h.version, h.message) for h in storage.get_history("docs/New-Name.md")] == [
        ("1.1", "expand"),
        ("1.0", "draft"),
    ]
    assert storage.get_version("docs/New-Name.md", "1.0").content == "v1\n"


def test_move_page_leaves_a_tombstone_saying_where_the_page_went(storage: LocalFileStorage) -> None:
    """`GET` on the old path still reports the page as gone, but "where did
    it go" now has an answer for anyone arriving from an old link or
    bookmark. Mirrors delete_page's `[deleted]` convention."""
    storage.write_page("Old-Name.md", "x\n", author="mingi")

    result = storage.move_page("Old-Name.md", "New-Name.md", author="mingi")

    tombstone = storage.get_history("Old-Name.md")
    assert [(h.version, h.author, h.message) for h in tombstone] == [
        (result.tombstone_version, "mingi", "[moved to New-Name.md]"),
    ]
    with pytest.raises(PageNotFoundError):
        storage.read_page("Old-Name.md")


def test_move_page_refuses_a_destination_that_already_exists(storage: LocalFileStorage) -> None:
    storage.write_page("Source.md", "source\n", author="m")
    storage.write_page("Taken.md", "do not lose me\n", author="m")

    with pytest.raises(DestinationExistsError) as caught:
        storage.move_page("Source.md", "Taken.md", author="m")

    assert caught.value.occupied_by_history is False
    assert storage.read_page("Taken.md").content == "do not lose me\n"
    assert storage.read_page("Source.md").content == "source\n", "a refused move must not move anything"


def test_move_page_refuses_a_destination_holding_only_a_deleted_pages_history(storage: LocalFileStorage) -> None:
    """A soft-deleted page has no live file, so it is invisible to GET and a
    caller can reasonably believe the name is free. Moving onto it would
    overwrite that page's entire past -- the one thing this storage's
    never-destroy-history rule forbids."""
    storage.write_page("Source.md", "source\n", author="m")
    storage.write_page("Deleted.md", "the deleted page's content\n", author="m")
    storage.delete_page("Deleted.md", author="m")

    with pytest.raises(DestinationExistsError) as caught:
        storage.move_page("Source.md", "Deleted.md", author="m")

    assert caught.value.occupied_by_history is True
    assert storage.get_version("Deleted.md", "1.0").content == "the deleted page's content\n"


def test_move_page_of_a_missing_page_is_a_404(storage: LocalFileStorage) -> None:
    with pytest.raises(PageNotFoundError):
        storage.move_page("Nothing.md", "Somewhere.md", author="m")


def test_move_page_onto_itself_is_rejected(storage: LocalFileStorage) -> None:
    storage.write_page("Same.md", "x\n", author="m")

    with pytest.raises(InvalidPagePathError):
        storage.move_page("Same.md", "Same.md", author="m")


def test_move_page_honours_if_match_on_the_source(storage: LocalFileStorage) -> None:
    """So a caller can decline to move a page that changed since they read
    it -- the same protection a write gets."""
    storage.write_page("Page.md", "v1\n", author="m")
    storage.write_page("Page.md", "v2\n", author="m")

    with pytest.raises(PageConflictError):
        storage.move_page("Page.md", "Moved.md", author="m", if_match='"1.0"')
    assert storage.page_exists("Page.md"), "a refused move must not move anything"

    storage.move_page("Page.md", "Moved.md", author="m", if_match='"1.1"')
    assert storage.page_exists("Moved.md")


def test_move_page_captures_an_out_of_band_edit_before_moving(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """An edit made in Obsidian and not yet recorded must not be lost to a
    rename. Same rule, same implementation, as write_page's."""
    storage.write_page("Page.md", "recorded\n", author="alice")
    (tmp_path / "wiki" / "Page.md").write_text("edited in obsidian\n", encoding="utf-8")

    storage.move_page("Page.md", "Renamed.md", author="bob")

    history = storage.get_history("Renamed.md")
    assert len(history) == 2
    assert history[0].author == "(external edit)"
    assert storage.read_page("Renamed.md").content == "edited in obsidian\n"


def test_move_page_seeds_a_page_that_only_ever_existed_on_disk(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """A page copied into the vault has no `.srcs` at all. It still has
    content, and that content must arrive at the new path as real history
    rather than as the first thing nobody recorded."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "Placed.md").write_text("from dropbox\n", encoding="utf-8")

    storage.move_page("Placed.md", "Filed.md", author="m")

    assert storage.read_page("Filed.md").content == "from dropbox\n"
    assert storage.get_version("Filed.md", "1.0").content == "from dropbox\n"


def test_move_page_reports_backlinks_without_touching_them_by_default(storage: LocalFileStorage) -> None:
    """Off by default: those links are now red, and this reports it rather
    than deciding for the author -- the same "report, never block" posture
    check-links already takes."""
    storage.write_page("Old.md", "x\n", author="m")
    storage.write_page("Hub.md", "See [[Old]].\n", author="alice")

    result = storage.move_page("Old.md", "New.md", author="m")

    assert result.backlinks == ["Hub.md"]
    assert result.rewritten == []
    assert storage.read_page("Hub.md").content == "See [[Old]].\n"
    assert len(storage.get_history("Hub.md")) == 1, "an untouched page must not gain a version"


def test_move_page_rewrites_backlinks_when_asked(storage: LocalFileStorage) -> None:
    storage.write_page("Old.md", "x\n", author="m")
    storage.write_page("Hub.md", "See [[Old]] and [[Old.md#Intro|옛 이름]].\n", author="alice")

    result = storage.move_page("Old.md", "docs/New.md", author="mingi", rewrite_links=True)

    assert result.rewritten == ["Hub.md"]
    assert storage.read_page("Hub.md").content == "See [[New]] and [[New.md#Intro|옛 이름]].\n"
    head = storage.get_history("Hub.md")[0]
    assert head.author == "mingi"
    assert head.message == "[link] Old.md -> docs/New.md"


def test_github_wiki_links_count_as_links_everywhere(storage: LocalFileStorage) -> None:
    """`[text](Page)` is a page link on screen, so backlinks, the graph, the
    missing-page report and a move all have to see it as one."""
    storage.write_page("Decision-Log.md", "x\n", author="m")
    storage.write_page("Hub.md", "| a | b |\n|---|---|\n| [결정](Decision-Log) |\n", author="m")
    storage.write_page("Text.md", "[[결정 기록|Decision-Log#A]] and [x](Ghost)\n", author="m")

    assert storage.get_backlinks("Decision-Log.md") == ["Hub.md", "Text.md"]
    graph = storage.get_link_graph()
    assert {(e.source, e.target) for e in graph.edges} == {
        ("Hub.md", "Decision-Log.md"),
        ("Text.md", "Decision-Log.md"),
        ("Text.md", "Ghost.md"),
    }
    assert storage.unresolved_links(storage.read_page("Text.md").content) == ["Ghost.md"]

    result = storage.move_page("Decision-Log.md", "Decisions.md", author="m", rewrite_links=True)
    assert result.rewritten == ["Hub.md", "Text.md"]
    assert "[결정](Decisions)" in storage.read_page("Hub.md").content
    assert "[[결정 기록|Decisions#A]]" in storage.read_page("Text.md").content


def test_move_page_link_rewriting_does_not_touch_code_spans(storage: LocalFileStorage) -> None:
    """A page that DOCUMENTS a link is the page most likely to mention a
    name being moved. Rewriting its examples would be silent corruption."""
    storage.write_page("Old.md", "x\n", author="m")
    storage.write_page("Doc.md", "Write `[[Old]]` to link. Real one: [[Old]].\n", author="alice")

    storage.move_page("Old.md", "New.md", author="m", rewrite_links=True)

    assert storage.read_page("Doc.md").content == "Write `[[Old]]` to link. Real one: [[New]].\n"


def test_move_page_rewrites_the_other_pages_even_when_one_cannot_be_rewritten(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """The move has already happened by then, so one page failing is not a
    reason to leave every OTHER page pointing at a name that is gone.

    The failing page is made unwritable but still READABLE -- its directory
    loses write permission, so `_atomic_write`'s rename cannot land while
    the scan that produced the backlink list still succeeds. An outright
    unreadable page would not reach this code path at all: `get_backlinks`
    does not scan a page it cannot read as a link SOURCE, so it never
    becomes a backlink in the first place.
    """
    storage.write_page("Old.md", "x\n", author="m")
    storage.write_page("Good.md", "[[Old]]\n", author="alice")
    storage.write_page("locked/Bad.md", "[[Old]]\n", author="alice")
    locked_dir = tmp_path / "wiki" / "locked"
    os.chmod(locked_dir, 0o500)  # r-x: listable and readable, not writable
    try:
        result = storage.move_page("Old.md", "New.md", author="m", rewrite_links=True)
    finally:
        os.chmod(locked_dir, 0o755)  # noqa: S103

    assert result.rewritten == ["Good.md"]
    assert sorted(result.backlinks) == ["Good.md", "locked/Bad.md"], "the failure stays visible as a backlink"
    assert storage.read_page("Good.md").content == "[[New]]\n"
    assert storage.read_page("locked/Bad.md").content == "[[Old]]\n", "the page that failed is untouched"


def test_move_page_between_folders_needs_no_link_edits(storage: LocalFileStorage) -> None:
    """Wikilink resolution keys on filename, so a page that moves without
    being renamed keeps every link working -- and must not churn a version
    onto other people's pages to prove it."""
    storage.write_page("Page.md", "x\n", author="m")
    storage.write_page("Hub.md", "See [[Page]].\n", author="alice")

    result = storage.move_page("Page.md", "archive/2026/Page.md", author="m", rewrite_links=True)

    assert result.rewritten == [], "the link text is already correct"
    assert len(storage.get_history("Hub.md")) == 1
    assert storage.get_backlinks("archive/2026/Page.md") == ["Hub.md"]


def test_move_page_does_not_deadlock_against_a_move_in_the_opposite_direction(
    storage: LocalFileStorage,
) -> None:
    """The reason `_locked_for_write_all()` exists. `A -> B` and `B -> A`
    running at once take the same two locks in opposite orders unless
    something imposes a global order -- the textbook deadlock cycle, and
    one that would hang a worker thread permanently rather than fail
    loudly. Acquiring the union of both paths' prefixes in sorted order is
    what removes it.

    A timeout, not a bare join: a deadlocked thread never returns, so
    without one this test would hang the whole suite instead of failing.
    """
    storage.write_page("A.md", "a\n", author="m")
    storage.write_page("B.md", "b\n", author="m")
    barrier = threading.Barrier(2)
    errors: list[Exception] = []

    def move(source: str, dest: str) -> None:
        barrier.wait()
        try:
            storage.move_page(source, dest, author="m")
        except WikiStorageError as exc:
            # One of the two necessarily loses -- its destination is
            # occupied, or its source already moved. That is a correct
            # outcome; hanging is not.
            errors.append(exc)

    threads = [
        threading.Thread(target=move, args=("A.md", "B.md")),
        threading.Thread(target=move, args=("B.md", "A.md")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive(), "move_page deadlocked"


def test_move_page_does_not_deadlock_when_both_paths_share_a_directory(
    storage: LocalFileStorage,
) -> None:
    """Sibling paths share every prefix above them, so the union of their
    prefix sets contains duplicates. `_lock_for()` hands back the SAME
    non-reentrant lock for a given prefix, so taking it twice in one thread
    is an instant self-deadlock -- deduplication is load-bearing, not
    tidiness."""
    storage.write_page("notes/a.md", "a\n", author="m")

    done = threading.Event()

    def move() -> None:
        storage.move_page("notes/a.md", "notes/b.md", author="m")
        done.set()

    thread = threading.Thread(target=move)
    thread.start()
    thread.join(timeout=10)
    assert done.is_set(), "move_page self-deadlocked on a shared directory prefix"
    assert storage.read_page("notes/b.md").content == "a\n"


# -- attachments are not pages --------------------------------------------


def test_an_image_embed_is_not_reported_as_a_broken_link(storage: LocalFileStorage) -> None:
    """`POST /check-links` exists to warn an author before they save. If it
    calls every attachment embed broken, it trains them -- and every agent
    on the MCP surface -- to "fix" markup that was already correct, the
    exact failure frontmatter aliases had (docs/SPEC.md §8)."""
    storage.write_page("Note.md", "x\n", author="m")

    assert storage.unresolved_links("![[diagram.png]] and ![[photo.JPG]]\n", "Note.md") == []
    # ...while a genuinely missing PAGE is still reported
    assert storage.unresolved_links("![[Ghost]]\n", "Note.md") == ["Ghost.md"]


def test_an_image_embed_is_not_a_graph_node(storage: LocalFileStorage) -> None:
    """Left in, every image in the wiki became its own dashed
    "missing page" node, so the graph filled with ghosts as the vault
    accumulated attachments."""
    storage.write_page("Note.md", "![[diagram.png]] and [[Real]]\n", author="m")
    storage.write_page("Real.md", "x\n", author="m")

    graph = storage.get_link_graph()

    assert graph.unresolved == []
    assert [(e.source, e.target) for e in graph.edges] == [("Note.md", "Real.md")]


def test_an_image_embed_does_not_create_a_backlink_to_a_same_named_page(storage: LocalFileStorage) -> None:
    """Only reachable when a page is literally named `diagram.png.md`, but
    then the renderer shows an image while this would report a backlink to
    that page -- the same disagreement, just rarer."""
    storage.write_page("diagram.png.md", "a page that happens to be named this\n", author="m")
    storage.write_page("Note.md", "![[diagram.png]]\n", author="m")

    assert storage.get_backlinks("diagram.png.md") == []


def test_move_page_qualifies_rewritten_links_when_the_new_name_collides(storage: LocalFileStorage) -> None:
    """Obsidian's "Shortest path when possible", where it earns its keep.

    Moving a page onto a basename another page already holds and then
    writing a bare `[[Meeting]]` does not produce a broken link -- it
    produces a WORKING link to the OTHER page. Nothing goes red, check-links
    has nothing to say, and the reader simply arrives somewhere else. This
    is the one link-rewriting failure that is invisible."""
    storage.write_page("archive/Meeting.md", "do not point at me\n", author="m")
    storage.write_page("Draft.md", "draft\n", author="m")
    storage.write_page("Hub.md", "see [[Draft]]\n", author="alice")

    storage.move_page("Draft.md", "projects/Meeting.md", author="m", rewrite_links=True)

    assert storage.read_page("Hub.md").content == "see [[projects/Meeting]]\n"
    index = markup.build_target_index(storage.list_page_paths())
    assert markup.resolve_target_path("projects/Meeting", index) == "projects/Meeting.md"
    assert storage.read_page("archive/Meeting.md").content == "do not point at me\n"


def test_move_page_keeps_links_bare_when_the_new_name_is_unambiguous(storage: LocalFileStorage) -> None:
    """The other half of the same rule: qualification is for collisions
    only, so an ordinary move must not churn every link into a long path.

    This is also what the two indexes in `_rewrite_backlinks` are for -- if
    the departed path counted as a rival for its own basename, a
    folder-only move like this one would qualify every link it touched."""
    storage.write_page("Solo.md", "x\n", author="m")
    storage.write_page("Ref.md", "[[Solo]]\n", author="alice")

    result = storage.move_page("Solo.md", "deep/nested/Solo.md", author="m", rewrite_links=True)

    assert storage.read_page("Ref.md").content == "[[Solo]]\n"
    assert result.rewritten == [], "the link text was already correct"
    assert len(storage.get_history("Ref.md")) == 1, "and no version was churned onto someone else's page"


# -- list_asset_paths(): the Vault is wider than the page set (SPEC §4.10) --


def test_list_asset_paths_returns_sorted_non_md_files(storage: LocalFileStorage) -> None:
    """The primitive G1 is built on: until this existed, nothing in the
    storage layer could enumerate an attachment at all -- `/assets/*` only
    ever answered about a path someone already named."""
    storage.write_page("notes.md", "a page\n", author="alice")
    (storage.root / "attachments").mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments" / "diagram.png").write_bytes(b"png")
    (storage.root / "attachments" / "Alpha.pdf").write_bytes(b"pdf")
    (storage.root / "loose.svg").write_bytes(b"svg")

    assert storage.list_asset_paths() == [
        "attachments/Alpha.pdf",
        "attachments/diagram.png",
        "loose.svg",
    ]


def test_list_asset_paths_and_list_page_paths_partition_the_vault(storage: LocalFileStorage) -> None:
    """The property that keeps the two listings from ever disagreeing about
    a file's existence: every visible file is in exactly one of them. A file
    in neither would be invisible to both the page tools and the orphan
    sweep -- the failure this method exists to end."""
    storage.write_page("notes.md", "a page\n", author="alice")
    (storage.root / "photo.png").write_bytes(b"png")
    (storage.root / "README.MD").write_bytes(b"uppercase suffix")  # not a page: the test is case-sensitive
    (storage.root / "no-extension").write_bytes(b"whatever")

    pages = set(storage.list_page_paths())
    assets = set(storage.list_asset_paths())

    assert pages == {"notes.md"}
    assert assets == {"photo.png", "README.MD", "no-extension"}
    assert pages & assets == set(), "a file must never be both"
    assert pages | assets == {"notes.md", "photo.png", "README.MD", "no-extension"}


def test_list_asset_paths_excludes_dot_segments_and_the_history_tree(storage: LocalFileStorage) -> None:
    """SPEC §9.1: dot-prefixed paths are invisible at every layer. Getting
    this wrong here would be worse than in the page listing -- `.srcs/` is
    one file per page, so an orphan sweep that saw it would report the
    entire history tree as unreferenced junk."""
    storage.write_page("notes.md", "a page\n", author="alice")
    (storage.root / ".obsidian").mkdir(parents=True, exist_ok=True)
    (storage.root / ".obsidian" / "app.json").write_text("{}\n")
    (storage.root / ".hidden.png").write_bytes(b"png")
    (storage.root / "visible.png").write_bytes(b"png")

    assert (storage.root / ".srcs" / "notes.md.srcs").is_file(), "test setup: history should exist"
    assert storage.list_asset_paths() == ["visible.png"]


def test_list_asset_paths_excludes_directories_and_dangling_symlinks(storage: LocalFileStorage) -> None:
    """The same non-file guards the page listing needs, for the same reason:
    an entry that is not a real file cannot be served, cannot be referenced,
    and would show up in an orphan report as a file nobody can delete."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "folder.png").mkdir()  # a directory that merely looks like an asset
    (storage.root / "dangling.png").symlink_to(storage.root / "nothing-here.png")
    (storage.root / "real.png").write_bytes(b"png")

    assert storage.list_asset_paths() == ["real.png"]


def test_list_asset_paths_excludes_a_root_escaping_symlink(storage: LocalFileStorage, tmp_path: Path) -> None:
    """Inherited from the page listing's round-14 fix, and it matters more
    here: `/assets/{path}` serves bytes. Listing a link that resolves outside
    WIKI_ROOT would advertise a file the route itself correctly refuses."""
    storage.root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "secret.png"
    outside.write_bytes(b"not yours")
    (storage.root / "innocuous.png").symlink_to(outside)
    (storage.root / "mine.png").write_bytes(b"png")

    assert storage.list_asset_paths() == ["mine.png"]


def test_list_asset_paths_lists_an_internal_symlink_target_once(storage: LocalFileStorage) -> None:
    """Round 21's dedupe, inherited: two names for one file are one file."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "notes").mkdir()
    (storage.root / "notes" / "real.png").write_bytes(b"png")
    (storage.root / "mirror.png").symlink_to(storage.root / "notes" / "real.png")

    assert storage.list_asset_paths() == ["notes/real.png"]


def test_list_asset_paths_permission_error_raises_storage_access_error(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guards are shared with the page listing rather than copied, so
    this asserts the sharing actually happened -- a second, hand-written
    walk would have quietly dropped this and every other round's fix."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "photo.png").write_bytes(b"png")

    real_mode = local_storage._mode

    def flaky_mode(path: Path, **kwargs: bool) -> int:
        if path.name == "photo.png":
            raise PermissionError("simulated TOCTOU permission error")
        return real_mode(path, **kwargs)

    monkeypatch.setattr(local_storage, "_mode", flaky_mode)
    with pytest.raises(StorageAccessError):
        storage.list_asset_paths()


def test_list_asset_paths_still_answers_when_the_history_tree_is_unusable(tmp_path: Path) -> None:
    """The one deliberate difference from `list_page_paths()`. Attachments
    are not version-controlled (SPEC §4.10 D10), so a broken `.srcs` says
    nothing about whether this answer is right -- and the orphan sweep is
    exactly the kind of thing worth still being able to run when something
    else about the wiki is already wrong."""
    root = tmp_path / "wiki"
    root.mkdir()
    (root / "photo.png").write_bytes(b"png")
    os.symlink(tmp_path / "nonexistent-history-target", root / ".srcs")

    storage = LocalFileStorage(root=root, history_dirname=".srcs")

    with pytest.raises(StorageMisconfiguredError):
        storage.list_page_paths()
    assert storage.list_asset_paths() == ["photo.png"]


def test_attachments_do_not_leak_into_the_page_listing_or_reconcile(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression pin for the two places an attachment must stay invisible.

    `list_page_paths()` is the obvious one. `reconcile()` is the one worth
    pinning: its report's `in_sync` is derived by subtraction in more than
    one consumer, so adding attachments to `scanned` would not fail loudly
    -- it would make every one of those consumers quietly wrong."""
    storage.write_page("notes.md", "before\n", author="alice")
    (tmp_path / "wiki" / "notes.md").write_text("edited in obsidian\n", encoding="utf-8")
    (storage.root / "attachments").mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments" / "diagram.png").write_bytes(b"png")

    assert storage.list_page_paths() == ["notes.md"]

    report = storage.reconcile()

    assert report.scanned == 1, "the attachment must not be counted as a scanned page"
    assert [p.path for p in report.captured] == ["notes.md"]
    assert report.skipped == []
    assert report.failed == []
    assert storage.list_asset_paths() == ["attachments/diagram.png"], "and it is still there afterwards"


# -- ambiguous_targets(): GPC-185's tie-break, made visible -----------------


def _ambiguous_targets_over(paths: list[str]):
    """`WikiStorage.ambiguous_targets()` driven by a path listing alone.

    The method is concrete on the ABC and needs nothing else, so the cases
    that matter here -- Unicode spellings a real filesystem will not let this
    machine create -- are exercised by handing it the listing directly rather
    than by writing files APFS would normalize on the way in."""

    class _Listing:
        list_page_paths = staticmethod(lambda: paths)
        alias_index = staticmethod(lambda: dict)

    return WikiStorage.ambiguous_targets(_Listing())


def test_ambiguous_targets_is_empty_while_every_name_is_unique(storage: LocalFileStorage) -> None:
    """The expected answer, and the reason to have this before the first
    collision rather than after."""
    storage.write_page("notes/Alpha.md", "a\n", author="alice")
    storage.write_page("archive/Beta.md", "b\n", author="alice")

    report = storage.ambiguous_targets()

    assert report.targets == []
    assert report.pages == 2


def test_ambiguous_targets_names_a_collision_and_who_currently_wins(storage: LocalFileStorage) -> None:
    """`[[Overview]]` resolves -- every time, to the same page. Which page is
    decided by whichever path sorts first, so alphabetical accident settles
    what the link means. That is what this reports."""
    storage.write_page("linkbrain/Overview.md", "a\n", author="alice")
    storage.write_page("archive/Overview.md", "b\n", author="alice")

    report = storage.ambiguous_targets()

    assert len(report.targets) == 1
    entry = report.targets[0]
    assert entry.target == "Overview.md"
    assert entry.kind == "filename"
    assert entry.candidates == ["archive/Overview.md", "linkbrain/Overview.md"]
    assert entry.resolves_to == "archive/Overview.md", "`a` sorts before `l`, and that is the whole basis"


def test_two_spellings_of_one_name_are_a_tie_even_though_both_match_exactly(storage: LocalFileStorage) -> None:
    """The exact-match exclusion settles things only while there is ONE exact
    match. NFC and NFD spellings of the same name are two files that both
    match the same key on a composition-preserving filesystem -- ext4, this
    app's deployment target, which is why `orphaned_assets()` already keeps a
    LIST per normalized form. `resolve_target_path()` returns whichever comes
    first in index order: deterministic, arbitrary, not even `min()`, and a
    tie all the same. The first version of this report dropped it."""
    nfc = "café.md"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd
    paths = [nfc, nfd]

    report = _ambiguous_targets_over(paths)

    (entry,) = report.targets
    assert entry.kind == "filename"
    assert sorted(entry.candidates) == sorted(paths)
    assert entry.resolves_to == markup.resolve_target_path(entry.target, markup.build_target_index(paths))


def test_a_single_exact_full_path_match_is_still_not_a_tie(storage: LocalFileStorage) -> None:
    """The case the exclusion exists for, kept working: one exact match names
    one page outright, so `[[notes/Foo]]` is settled even while
    `a/notes/Foo.md` shares its suffix."""
    reported = {t.target for t in _ambiguous_targets_over(["notes/Foo.md", "a/notes/Foo.md"]).targets}

    assert "notes/Foo.md" not in reported
    assert "Foo.md" in reported


def test_a_move_that_died_between_its_two_renames_reads_as_a_rename(storage: LocalFileStorage) -> None:
    """SPEC section 4.7 describes this state precisely: `move_page()` renames
    the live `.md` FIRST so that a crash in between leaves the page readable
    under its new name with history stranded at the old one. Nothing until now
    could say that had happened -- and it is the single most useful thing this
    report can be right about, since the fix is to finish the move."""
    storage.write_page("Old.md", "unique body\n", author="alice")
    (storage.root / "Old.md").rename(storage.root / "New.md")

    (change,) = storage.external_changes().changes

    assert (change.path, change.verdict, change.moved_to) == ("Old.md", "renamed", "New.md")


def test_ambiguous_targets_reports_the_alias_tie_break_too(storage: LocalFileStorage) -> None:
    """`resolve_target_path()` has TWO `min()` calls, and the first version of
    this report saw only one -- which made its single claim, "here is what the
    tie-break decides", false for half the places it decides. `[[Shared]]`
    resolves by alias, arbitrarily, and nothing else in the app says so."""
    storage.write_page("zeta/A.md", '---\naliases: ["Shared"]\n---\nx\n', author="alice")
    storage.write_page("alpha/B.md", '---\naliases: ["Shared"]\n---\ny\n', author="alice")

    (entry,) = storage.ambiguous_targets().targets

    assert entry.kind == "alias"
    assert entry.target == "Shared", "the alias as declared -- no `.md`, since an alias is a name"
    assert entry.candidates == ["alpha/B.md", "zeta/A.md"]
    assert entry.resolves_to == "alpha/B.md"


def test_the_alias_verdict_agrees_with_what_resolution_actually_does(storage: LocalFileStorage) -> None:
    """Same property the filename half is held to: `resolves_to` must be what
    a link ACTUALLY reaches, asked of `resolve_target_path` rather than
    restated."""
    storage.write_page("zeta/A.md", '---\naliases: ["Shared"]\n---\nx\n', author="alice")
    storage.write_page("alpha/B.md", '---\naliases: ["Shared"]\n---\ny\n', author="alice")

    (entry,) = storage.ambiguous_targets().targets
    resolved = markup.resolve_target_path(
        entry.target, markup.build_target_index(storage.list_page_paths()), storage.alias_index()
    )

    assert entry.resolves_to == resolved


def test_ambiguous_targets_agrees_with_what_resolution_actually_does(storage: LocalFileStorage) -> None:
    """The one property that makes this report worth reading: `resolves_to`
    has to be what a link ACTUALLY reaches, not a second guess at it. A report
    that described a different rule than the renderer follows would be worse
    than no report."""
    storage.write_page("zeta/Dup.md", "a\n", author="alice")
    storage.write_page("alpha/Dup.md", "b\n", author="alice")
    storage.write_page("mid/Dup.md", "c\n", author="alice")

    report = storage.ambiguous_targets()
    index = markup.build_target_index(storage.list_page_paths())

    for entry in report.targets:
        assert entry.kind == "filename"
        assert entry.resolves_to == markup.resolve_target_path(entry.target, index)


def test_a_spelling_that_names_one_page_exactly_is_not_reported(storage: LocalFileStorage) -> None:
    """A full path is a key in the same index, and an exact match beats a
    suffix match -- so `[[notes/Foo]]` names `notes/Foo.md` outright even
    while `a/notes/Foo.md` also ends that way. Unambiguous by construction,
    so it does not belong on a list of things to decide."""
    storage.write_page("notes/Foo.md", "a\n", author="alice")
    storage.write_page("a/notes/Foo.md", "b\n", author="alice")

    reported = {t.target for t in storage.ambiguous_targets().targets}

    assert "notes/Foo.md" not in reported, "this spelling resolves exactly, with no tie to break"
    assert "Foo.md" in reported, "while the bare name is still decided by the tie-break"


def test_ambiguous_targets_leaves_attachments_out(storage: LocalFileStorage) -> None:
    """Their side of the same index refuses to choose (§4.10 D4) rather than
    picking one, so an ambiguous attachment fails visibly at the point of use.
    Listing both would make this report's single claim -- something is being
    decided for you silently -- false for half its entries."""
    storage.write_page("Page.md", "x\n", author="alice")
    for folder in ("a", "b"):
        (storage.root / folder).mkdir(parents=True, exist_ok=True)
        (storage.root / folder / "dup.png").write_bytes(b"png")

    assert storage.ambiguous_targets().targets == []
    assert len(storage.list_asset_paths()) == 2, "the collision is real, it just is not this report's subject"


# -- external_changes(): the gap reconcile cannot see (SPEC §9.3 G3) --------


def test_external_changes_is_silent_on_a_wiki_nobody_touched_from_outside(storage: LocalFileStorage) -> None:
    storage.write_page("notes.md", "content\n", author="alice")

    report = storage.external_changes()

    assert report.changes == []
    assert report.scanned == 0
    assert report.complete is True


def test_a_page_deleted_through_the_wiki_is_not_an_external_change(storage: LocalFileStorage) -> None:
    """The `[deleted]` tombstone IS the wiki saying what happened. Reporting it
    would turn every ordinary deletion into a mystery to investigate."""
    storage.write_page("notes.md", "content\n", author="alice")
    storage.delete_page("notes.md", author="alice")

    report = storage.external_changes()

    assert report.changes == []
    assert report.scanned == 1, "it was still a candidate -- history with no live page -- before being explained"


def test_a_page_moved_through_the_wiki_is_not_an_external_change(storage: LocalFileStorage) -> None:
    storage.write_page("old.md", "content\n", author="alice")
    storage.move_page("old.md", "new.md", author="alice")

    report = storage.external_changes()

    assert report.changes == []


def test_a_file_deleted_outside_the_wiki_is_reported_as_deleted(storage: LocalFileStorage) -> None:
    storage.write_page("gone.md", "unique content\n", author="alice")
    (storage.root / "gone.md").unlink()

    report = storage.external_changes()

    assert [(c.path, c.verdict, c.moved_to) for c in report.changes] == [("gone.md", "deleted", None)]
    assert report.complete is True


def test_a_file_renamed_outside_the_wiki_is_reported_with_where_it_went(storage: LocalFileStorage) -> None:
    """The case SPEC §9.3 G3 calls strictly worse than a delete: the old
    history is orphaned AND a competing chain starts at the new path AND every
    backlink still names the dead one."""
    storage.write_page("old.md", "unique content\n", author="alice")
    (storage.root / "old.md").rename(storage.root / "new.md")

    report = storage.external_changes()

    assert [(c.path, c.verdict, c.moved_to) for c in report.changes] == [("old.md", "renamed", "new.md")]


def test_a_rename_is_still_recognised_after_reconcile_has_captured_the_new_file(
    storage: LocalFileStorage,
) -> None:
    """The window this design had to survive. `reconcile()` runs every few
    minutes behind the snapshot timer and writes a v1.0 `(external edit)` at
    the new path, so "the destination has no history" is true for minutes at
    most. Matching on "no history OR only capture's own commit" is what keeps
    the answer available afterwards."""
    storage.write_page("old.md", "unique content\n", author="alice")
    (storage.root / "old.md").rename(storage.root / "new.md")
    storage.reconcile()

    report = storage.external_changes()

    assert [(c.path, c.verdict, c.moved_to) for c in report.changes] == [("old.md", "renamed", "new.md")]


@pytest.mark.parametrize(
    ("body", "label"),
    [
        ("some unique body text", "no trailing newline"),
        ("some unique body text\r\n", "CRLF"),
    ],
)
def test_a_rename_matches_through_simple_rcs_own_eol_policy_not_raw_bytes(
    storage: LocalFileStorage, body: str, label: str
) -> None:
    """The live bytes and HEAD differ by EOL alone, and that is not an edit.

    `SimpleRCS.commit()` appends a trailing newline to any non-empty text and
    its history is LF-canonical, so a `.md` file written straight into the vault
    -- the ordinary shape for a note Obsidian saved, and out-of-band files are
    first class here -- need not equal its own HEAD byte for byte. Comparing raw
    made `external_changes()` answer `deleted` for a page sitting right there
    under a new name. The strictness this report wants is about EDITS: it is
    `_for_simple_rcs()` on both sides, the same transform `write_page()`'s
    no-op guard uses, that keeps it about edits only.

    The two cases are not symmetric and that is deliberate. The newline is the
    one that was broken: it is added at COMMIT time and nothing takes it back
    off. The CRLF case pins a property that already held for a second reason --
    `read_text()` folds `\\r\\n` on the way in -- so it guards the day someone
    reads these bytes without universal newlines.
    """
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "old.md").write_text(body, encoding="utf-8", newline="")
    storage.reconcile()
    assert (storage.root / "old.md").read_bytes() == body.encode("utf-8"), (
        f"{label}: reconcile must leave the file's own bytes alone -- that is what makes this gap reachable"
    )
    (storage.root / "old.md").rename(storage.root / "new.md")

    report = storage.external_changes()

    assert [(c.path, c.verdict, c.moved_to) for c in report.changes] == [("old.md", "renamed", "new.md")]


def test_a_page_with_a_life_of_its_own_is_not_claimed_as_a_rename_target(storage: LocalFileStorage) -> None:
    """Content equality with a page that has its own history is a coincidence,
    not evidence. Claiming it would tell someone to move a history onto a page
    that already has one."""
    storage.write_page("old.md", "shared content\n", author="alice")
    storage.write_page("other.md", "something else\n", author="alice")
    storage.write_page("other.md", "shared content\n", author="alice", if_match="1.0")
    (storage.root / "old.md").unlink()

    report = storage.external_changes()

    assert [c.verdict for c in report.changes] == ["unclear"]
    assert "history of its own" in report.changes[0].reason


def test_two_pages_holding_the_same_content_make_a_rename_unclear(storage: LocalFileStorage) -> None:
    """D4's reasoning, applied to histories: refuse to choose rather than pick
    one and be silently wrong."""
    storage.write_page("old.md", "shared\n", author="alice")
    (storage.root / "old.md").unlink()
    (storage.root / "a.md").write_text("shared\n", encoding="utf-8")
    (storage.root / "b.md").write_text("shared\n", encoding="utf-8")

    report = storage.external_changes()

    assert [c.verdict for c in report.changes] == ["unclear"]
    assert "more than one live page" in report.changes[0].reason
    assert "a.md" in report.changes[0].reason and "b.md" in report.changes[0].reason


def test_an_empty_page_never_matches_because_every_empty_page_is_identical(storage: LocalFileStorage) -> None:
    """Obsidian makes an empty daily note every time someone opens one, so
    content equality carries no information here at all."""
    storage.write_page("empty.md", "\n", author="alice")
    (storage.root / "empty.md").unlink()
    (storage.root / "another-empty.md").write_text("\n", encoding="utf-8")

    report = storage.external_changes()

    assert [c.verdict for c in report.changes] == ["unclear"]
    assert "empty" in report.changes[0].reason


def test_the_expensive_scan_does_not_run_when_nothing_is_orphaned(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pass 3 is an O(pages) content read and the steady state is that pass 2
    empties the candidate set, so the common tick must not pay for it."""
    storage.write_page("notes.md", "content\n", author="alice")
    storage.write_page("more.md", "other\n", author="alice")
    reads = []
    original = LocalFileStorage._read_page_content_within_aggregate_budget

    def _counting(self, path, total):  # noqa: ANN001, ANN202
        reads.append(path)
        return original(self, path, total)

    monkeypatch.setattr(LocalFileStorage, "_read_page_content_within_aggregate_budget", _counting)

    storage.external_changes()

    assert reads == [], "no orphan candidates survived, so no page content should have been read"


def test_an_unreadable_history_is_reported_incomplete_not_passed_over(storage: LocalFileStorage) -> None:
    """The finding this test exists for: a corrupted `.srcs` produced NO entry
    and `complete: true` -- silence reading as "nothing happened", which is the
    one answer this report must never give wrongly.

    Measured, and the measurement is the point: `get_history()` returns `[]`
    for a corrupted history rather than raising, so an `except` around it never
    fires. The empty result is the corruption signal here."""
    storage.write_page("gone.md", "unique body\n", author="alice")
    storage.write_page("kept.md", "other body\n", author="alice")
    (storage.root / "gone.md").unlink()
    (storage.root / ".srcs" / "gone.md.srcs").write_text("not an rcs file", encoding="utf-8")

    report = storage.external_changes()

    assert report.changes == [], "nothing can be said about a history that cannot be read"
    assert report.unscanned == ["gone.md"], "but it must be named rather than passed over"
    assert report.complete is False


def test_a_live_page_that_cannot_be_read_makes_the_report_incomplete(storage: LocalFileStorage) -> None:
    """Biases toward `deleted`: an unread page cannot be matched, so a history
    that really was a rename of it is reported as a deletion."""
    storage.write_page("old.md", "unique body\n", author="alice")
    (storage.root / "old.md").rename(storage.root / "new.md")
    (storage.root / "new.md").write_bytes(b"\xff\xfe not utf-8")

    report = storage.external_changes()

    assert [c.verdict for c in report.changes] == ["deleted"]
    assert report.unscanned == ["new.md"]
    assert report.complete is False, "and the verdict above is only as good as this"


def test_list_history_paths_is_empty_before_anything_has_been_written(tmp_path: Path) -> None:
    """No `.srcs` tree yet is an ordinary state, not a misconfiguration."""
    assert LocalFileStorage(tmp_path / "brand-new-vault").list_history_paths() == []


def test_list_history_paths_skips_a_symlink_leaving_the_history_tree(
    storage: LocalFileStorage, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The page walker refuses to list a symlink resolving outside the root and
    this one has to match, or the two lists disagree about what exists and
    `external_changes()` reads that disagreement as a page having vanished."""
    storage.write_page("real.md", "x\n", author="alice")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "elsewhere.md.srcs").write_text("z", encoding="utf-8")
    (storage.root / ".srcs" / "leaked.md.srcs").symlink_to(outside / "elsewhere.md.srcs")

    with caplog.at_level(logging.WARNING):
        assert storage.list_history_paths() == ["real.md"]
    assert "resolves outside the history tree" in caplog.text


def test_list_history_paths_does_not_descend_into_a_symlinked_directory(
    storage: LocalFileStorage, tmp_path: Path
) -> None:
    """Pins the `os.walk()` behaviour the guard above is calibrated against.
    Measured while auditing: an entry cannot be reached THROUGH a symlinked
    directory because the walk does not follow one, so the leaf is the only
    symlink that can appear. If this test ever fails, the resolve check above
    is the thing standing between that change and a leak -- which is why it is
    written unconditionally rather than gated on `is_symlink()`."""
    storage.write_page("real.md", "x\n", author="alice")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leaked.md.srcs").write_text("z", encoding="utf-8")
    (storage.root / ".srcs" / "sub").symlink_to(outside, target_is_directory=True)

    assert storage.list_history_paths() == ["real.md"]


def test_list_history_paths_excludes_dot_segments_and_non_files(storage: LocalFileStorage) -> None:
    """Identical exclusions to the page listing, deliberately: "in one list but
    not the other" only means something while both agree on what a page path
    is."""
    storage.write_page("real.md", "x\n", author="alice")
    (storage.root / ".srcs" / ".hidden").mkdir()
    (storage.root / ".srcs" / ".hidden" / "sneaky.md.srcs").write_text("z", encoding="utf-8")
    (storage.root / ".srcs" / "a-directory.md.srcs").mkdir()
    (storage.root / ".srcs" / "dangling.md.srcs").symlink_to(storage.root / ".srcs" / "nothing-here")

    assert storage.list_history_paths() == ["real.md"]


def test_list_history_paths_skips_a_non_utf8_filename(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Same finding as `list_page_paths()`'s own round-37 one, same injection
    approach: APFS refuses to create the real trigger, so the surrogate-laden
    name is fed through the walk the method actually uses. Left unguarded it
    reaches `ExternalChangeRead.path` and crashes JSON serialization."""
    storage.write_page("real.md", "x\n", author="alice")
    history_root = storage.root / ".srcs"
    real_walk = local_storage._walk_tree

    def fake_walk(top: Path):
        for dir_path, dirnames, filenames in real_walk(top):
            if dir_path == history_root:
                filenames = [*filenames, "bad-\udcff.md.srcs"]
            yield dir_path, dirnames, filenames

    monkeypatch.setattr(local_storage, "_walk_tree", fake_walk)

    with caplog.at_level(logging.WARNING):
        assert storage.list_history_paths() == ["real.md"]
    assert "not valid UTF-8" in caplog.text


def test_an_orphan_whose_last_version_cannot_be_read_is_unclear_not_deleted(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Content is the only evidence this report has, so failing to read it is
    not evidence of anything -- least of all of a deletion."""
    storage.write_page("gone.md", "unique body\n", author="alice")
    (storage.root / "gone.md").unlink()

    def boom(self: LocalFileStorage, path: str, version: str) -> PageContent:
        raise StorageAccessError(path)

    monkeypatch.setattr(LocalFileStorage, "get_version", boom)

    report = storage.external_changes()

    assert [c.verdict for c in report.changes] == ["unclear"]
    assert "could not be read" in report.changes[0].reason


def test_list_history_paths_per_entry_permission_error_raises_rather_than_shrinking(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page and asset listings both raise here, and this one has to as
    well -- for a sharper reason than symmetry. A silently dropped history
    entry makes `external_changes()` answer "that page was never orphaned",
    so a page genuinely gone from the vault goes unreported while the report
    still calls itself complete."""
    storage.write_page("real.md", "x\n", author="alice")
    real_mode = local_storage._mode

    def flaky_mode(path: Path, **kwargs: bool) -> int:
        if path.name == "real.md.srcs":
            raise PermissionError("simulated TOCTOU permission error")
        return real_mode(path, **kwargs)

    monkeypatch.setattr(local_storage, "_mode", flaky_mode)

    with pytest.raises(StorageAccessError):
        storage.list_history_paths()


def test_list_history_paths_ignores_a_file_that_is_only_the_suffix(storage: LocalFileStorage) -> None:
    """A file literally named `.srcs` inside the history tree names no page."""
    storage.write_page("real.md", "x\n", author="alice")
    (storage.root / ".srcs" / ".srcs").write_text("z", encoding="utf-8")

    assert storage.list_history_paths() == ["real.md"]


def test_a_history_that_errors_on_read_is_reported_incomplete(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The `except` arm beside the measured empty-result one. Both mean the
    same thing to this report -- a history it cannot read, next to a page that
    is gone -- so both have to leave a mark rather than a silence."""
    storage.write_page("gone.md", "unique body\n", author="alice")
    (storage.root / "gone.md").unlink()

    def boom(self: LocalFileStorage, path: str, limit: int | None = None) -> list:
        raise StorageAccessError(path)

    monkeypatch.setattr(LocalFileStorage, "get_history", boom)

    report = storage.external_changes()

    assert report.changes == []
    assert report.unscanned == ["gone.md"]
    assert report.complete is False


def test_external_changes_treats_a_page_that_vanished_mid_scan_as_unscanned(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same race `orphaned_assets()` documents, with the same conservative
    answer -- and it bites harder here: an unread page cannot be matched, so
    the orphan that really WAS renamed to it gets reported as a deletion."""
    storage.write_page("old.md", "unique body\n", author="alice")
    storage.write_page("bystander.md", "other\n", author="alice")
    (storage.root / "old.md").rename(storage.root / "new.md")

    real = storage.list_page_paths

    def snapshot_then_remove() -> list[str]:
        paths = real()
        os.rename(storage.root / "new.md", storage.root / "moved-again.md")
        return paths

    monkeypatch.setattr(storage, "list_page_paths", snapshot_then_remove)

    report = storage.external_changes()

    assert "new.md" in report.unscanned
    assert report.complete is False
    assert [c.verdict for c in report.changes] == ["deleted"], "and this verdict is only as good as `complete`"


def test_list_history_paths_raises_when_a_history_subdirectory_cannot_be_listed(
    storage: LocalFileStorage,
) -> None:
    """`os.walk()` swallows a directory it cannot scan and yields nothing for
    it, which would shrink this answer with no signal at all -- the same
    finding `_list_vault_paths()` carries its `onerror` for. Here a shrunk
    answer means a page whose history is under that directory looks like it
    was never orphaned."""
    storage.write_page("locked/inside.md", "x\n", author="alice")
    locked = storage.root / ".srcs" / "locked"
    locked.chmod(0o000)
    try:
        with pytest.raises(StorageAccessError):
            storage.list_history_paths()
    finally:
        locked.chmod(0o755)


def test_a_candidate_whose_history_cannot_be_read_does_not_get_a_claim_made_about_it(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`unclear` either way -- but the sentence is what a person acts on, and
    "it has a history of its own" asserts exactly the thing that could not be
    checked."""
    storage.write_page("old.md", "unique body\n", author="alice")
    (storage.root / "old.md").rename(storage.root / "new.md")

    real = LocalFileStorage.get_history

    def selective(self: LocalFileStorage, path: str, limit: int | None = None) -> list:
        if path == "new.md":
            raise StorageAccessError(path)
        return real(self, path, limit)

    monkeypatch.setattr(LocalFileStorage, "get_history", selective)

    report = storage.external_changes()

    assert [c.verdict for c in report.changes] == ["unclear"]
    assert report.changes[0].reason == "new.md holds this content but its own history could not be read"


def test_list_history_paths_maps_an_os_error_on_the_history_root_to_misconfigured(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defensive rather than reachable: `_check_root_is_usable()` and
    `_check_history_dir_is_usable()` both run first and raise the same error
    for the ordinary permission case (measured). What is left is a TOCTOU, and
    what this pins is that it surfaces as `StorageMisconfiguredError` rather
    than a bare `OSError` escaping into a raw 500."""
    storage.write_page("real.md", "x\n", author="alice")
    real_mode = local_storage._mode

    def flaky_mode(path: Path, **kwargs: bool) -> int:
        if path.name == ".srcs":
            raise OSError("simulated TOCTOU")
        return real_mode(path, **kwargs)

    monkeypatch.setattr(local_storage, "_mode", flaky_mode)

    with pytest.raises(StorageMisconfiguredError):
        storage.list_history_paths()


def test_a_stray_srcs_file_does_not_make_the_report_permanently_incomplete(
    storage: LocalFileStorage, caplog: pytest.LogCaptureFixture
) -> None:
    """`junk.srcs` names no page -- `_history_fs_path()` only ever writes
    `<page>.md.srcs` -- so it can never appear on the page side either.

    Returned anyway, it became a path `external_changes()` could not read,
    which landed in `unscanned` and turned `complete` false FOREVER on a wiki
    with nothing wrong. A flag that is always on is a flag people learn to
    ignore, which is section 9.6's own argument about banners, reached through
    a stray file instead of a stopped backup."""
    storage.write_page("ok.md", "x\n", author="alice")
    (storage.root / ".srcs" / "junk.srcs").write_text("not a page history", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert storage.list_history_paths() == ["ok.md"]
    assert "names no page" in caplog.text, "dropped, but not silently"

    report = storage.external_changes()

    assert report.unscanned == []
    assert report.complete is True


def test_list_history_paths_answers_in_page_paths_not_history_paths(storage: LocalFileStorage) -> None:
    """So the two lists can be compared directly -- which is the entire point
    of having this one."""
    storage.write_page("notes/deep.md", "content\n", author="alice")

    assert storage.list_history_paths() == ["notes/deep.md"]


# -- unresolved_assets(): the false negative §4.8 opened (SPEC §4.10 step 3) --


def test_unresolved_assets_reports_an_embed_that_names_no_file(storage: LocalFileStorage) -> None:
    """Section 4.8 stopped `check_links` calling working images broken, and in
    the same motion made a genuinely broken one invisible to everything. A
    browser draws a broken image without complaining, so nothing else in the
    stack was ever going to mention it."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir()
    (storage.root / "attachments" / "diagram.png").write_bytes(b"png")

    assert storage.unresolved_assets("![[diagram.png]]\n") == []
    assert storage.unresolved_assets("![[missing.png]]\n") == ["missing.png"]


def test_unresolved_assets_reports_an_ambiguous_target(storage: LocalFileStorage) -> None:
    """D4 has the renderer refuse to choose between two same-named
    attachments, so the embed really is broken on the page. Reporting it is
    the honest description of what the reader gets -- staying quiet would
    make the one case D4 exists for the one case nobody hears about."""
    storage.root.mkdir(parents=True, exist_ok=True)
    for folder in ("a", "b"):
        (storage.root / folder).mkdir()
        (storage.root / folder / "dup.png").write_bytes(b"png")

    assert storage.unresolved_assets("![[dup.png]]\n") == ["dup.png"]


def test_unresolved_assets_normalizes_and_deduplicates(storage: LocalFileStorage) -> None:
    """Two spellings of one filename in different Unicode compositions are
    one missing file, not two -- the same reasoning the graph applies to
    unresolved page targets, and a live case for this wiki's Korean content
    rather than a contrived one."""
    storage.root.mkdir(parents=True, exist_ok=True)
    nfc = unicodedata.normalize("NFC", "café.png")
    nfd = unicodedata.normalize("NFD", "café.png")
    assert nfc != nfd  # sanity

    assert storage.unresolved_assets(f"![[{nfc}]] ![[{nfd}]] ![[{nfc}]]\n") == [nfc]


def test_unresolved_assets_ignores_a_plain_link_to_an_image_name(storage: LocalFileStorage) -> None:
    """Section 4.8's asymmetry, from the other side: without the bang,
    `[[diagram.png]]` really does mean a page called `diagram.png.md`, so it
    belongs to `unresolved_links()` and must not be double-reported here."""
    storage.root.mkdir(parents=True, exist_ok=True)

    assert storage.unresolved_assets("[[diagram.png]]\n") == []
    assert storage.unresolved_links("[[diagram.png]]\n") == ["diagram.png.md"]


def test_unresolved_links_still_says_nothing_about_attachments(storage: LocalFileStorage) -> None:
    """The split is the point. Folding a missing attachment into
    `unresolved_links()` would push it through `normalize_wikilink_target()`
    and report `missing.png.md` -- asking the author to create a page that
    should never exist, which is precisely the misreport section 4.8
    removed."""
    storage.root.mkdir(parents=True, exist_ok=True)

    assert storage.unresolved_links("![[missing.png]]\n") == []
    assert storage.unresolved_assets("![[missing.png]]\n") == ["missing.png"]


def test_a_broken_attachment_is_not_a_graph_node(storage: LocalFileStorage) -> None:
    """A decision, not an omission. The graph shows how PAGES relate, and a
    missing image is not a page relationship -- a dashed "missing" node for
    one would be section 4.8's ghost-node bug again, merely narrowed to the
    broken ones. `check_links` is the surface whose job is saying what is
    broken, and it does."""
    storage.write_page("Note.md", "![[missing.png]] and [[Ghost]]\n", author="alice")

    graph = storage.get_link_graph()

    assert graph.unresolved == ["Ghost.md"], "the missing page shows; the missing image does not"
    assert all("missing.png" not in edge.target for edge in graph.edges)
    assert storage.unresolved_assets("![[missing.png]]\n") == ["missing.png"], "reported here instead"


# -- orphaned_assets(): attachments nothing points at (SPEC §4.10 step 5) --


def test_orphaned_assets_finds_what_no_page_embeds(storage: LocalFileStorage) -> None:
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir()
    for name in ("used.png", "lonely.png", "also-lonely.pdf"):
        (storage.root / "attachments" / name).write_bytes(b"x")
    storage.write_page("Doc.md", "![[used.png]]\n", author="alice")

    report = storage.orphaned_assets()

    assert report.orphans == ["attachments/also-lonely.pdf", "attachments/lonely.png"]
    assert report.assets == 3
    assert report.scanned == 1
    assert report.complete is True
    assert report.unscanned == []


def test_orphaned_assets_counts_an_ambiguous_embed_as_using_every_candidate(storage: LocalFileStorage) -> None:
    """The trap this report exists to avoid. D4 has the renderer REFUSE to
    choose between two same-named attachments, so `resolve_asset_path()`
    returns None for `![[dup.png]]` -- and reusing that answer here would put
    both files on a list people read as "safe to delete" while a page is
    rendering one of them. Deletion has to ask a different question from
    rendering: not "which one", but "could anything point here"."""
    storage.root.mkdir(parents=True, exist_ok=True)
    for folder in ("a", "b"):
        (storage.root / folder).mkdir()
        (storage.root / folder / "dup.png").write_bytes(b"x")
    (storage.root / "nobody.png").write_bytes(b"x")
    storage.write_page("Doc.md", "![[dup.png]]\n", author="alice")

    report = storage.orphaned_assets()

    assert "a/dup.png" not in report.orphans
    assert "b/dup.png" not in report.orphans
    assert report.orphans == ["nobody.png"]


def test_orphaned_assets_reports_itself_incomplete_when_a_page_cannot_be_read(storage: LocalFileStorage) -> None:
    """A page whose content could not be read had its embeds go unseen, so an
    attachment only it uses looks unreferenced. Returning the shorter list
    with no signal is the exact silent-wrongness this whole section of the
    SPEC exists to prevent -- relocated to the one report where being wrong
    costs a file."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "photo.png").write_bytes(b"x")
    storage.write_page("Good.md", "no embeds here\n", author="alice")
    (storage.root / "Bad.md").write_bytes(b"\xff\xfe not utf-8 \x00")

    report = storage.orphaned_assets()

    assert report.complete is False
    assert report.unscanned == ["Bad.md"]
    assert report.scanned == 1
    assert report.orphans == ["photo.png"], "still answered -- but flagged, not silently trusted"


def test_orphaned_assets_is_incomplete_when_the_scan_budget_is_spent(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other way a page goes unseen. Shares the aggregate cap with
    get_backlinks()/get_link_graph() rather than reimplementing it, so this
    also pins that the shared helper is actually the one being used."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "photo.png").write_bytes(b"x")
    storage.write_page("Big.md", "![[photo.png]]\n", author="alice")

    monkeypatch.setattr("moziwiki.storage.local._MAX_AGGREGATE_SCAN_BYTES", 1)

    report = storage.orphaned_assets()

    assert report.complete is False
    assert report.unscanned == ["Big.md"]
    assert report.orphans == ["photo.png"], "the reference was never seen -- which is why complete is False"


def test_orphaned_assets_ignores_a_plain_link_to_an_image_name(storage: LocalFileStorage) -> None:
    """Without the bang, `[[photo.png]]` targets a PAGE called photo.png.md
    (SPEC §4.8's asymmetry) -- it is not a use of the attachment, so it must
    not keep the file off this list."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "photo.png").write_bytes(b"x")
    storage.write_page("Doc.md", "[[photo.png]]\n", author="alice")

    assert storage.orphaned_assets().orphans == ["photo.png"]


def test_orphaned_assets_sees_an_embed_written_only_in_obsidian(storage: LocalFileStorage, tmp_path: Path) -> None:
    """Reads live files, not history -- the premise the whole project rests
    on. An attachment referenced by an edit that never went through the API
    must not be reported as unused."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "photo.png").write_bytes(b"x")
    storage.write_page("Doc.md", "nothing yet\n", author="alice")
    (tmp_path / "wiki" / "Doc.md").write_text("![[photo.png]]\n", encoding="utf-8")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_counts_ordinary_markdown_image_references(storage: LocalFileStorage) -> None:
    """Found by exercising the finished feature end to end rather than by
    reading it. `extract_wikilinks()` sees only `![[...]]`, so an image written
    in plain CommonMark -- which mistune renders and `/assets/*` serves, i.e.
    one the reader is looking at right now -- was reported as safe to delete.
    That is precisely the outcome this report exists to prevent, so both
    spellings of the destination count, and links count as well as images."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir()
    for name in ("wikilink.png", "absolute.png", "relative.png", "linked.pdf", "spaced name.png", "lonely.png"):
        (storage.root / "attachments" / name).write_bytes(b"x")
    storage.write_page(
        "Doc.md",
        "![[wikilink.png]]\n\n"
        "![a](/assets/attachments/absolute.png)\n\n"
        "![r](attachments/relative.png)\n\n"
        "[d](/assets/attachments/linked.pdf)\n\n"
        "![s](<attachments/spaced name.png>)\n",
        author="alice",
    )

    assert storage.orphaned_assets().orphans == ["attachments/lonely.png"]


def test_orphaned_assets_ignores_external_urls(storage: LocalFileStorage) -> None:
    """An off-site image is not a use of anything in this vault, so it must not
    keep a same-named local file alive."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "logo.png").write_bytes(b"x")
    storage.write_page("Doc.md", "![x](https://example.com/logo.png)\n", author="alice")

    assert storage.orphaned_assets().orphans == ["logo.png"]


def test_orphaned_assets_matches_a_url_by_path_not_by_basename(storage: LocalFileStorage) -> None:
    """A wikilink target is a NAME and resolves by basename; a URL is already a
    LOCATION. Widening URLs to basename matching would let a link to one folder's
    file keep an unrelated same-named file in another folder alive forever."""
    storage.root.mkdir(parents=True, exist_ok=True)
    for folder in ("notes", "other"):
        (storage.root / folder).mkdir()
        (storage.root / folder / "x.png").write_bytes(b"y")
    storage.write_page("Doc.md", "![a](/assets/notes/x.png)\n", author="alice")

    assert storage.orphaned_assets().orphans == ["other/x.png"]


def test_orphaned_assets_counts_a_frontmatter_image_property(storage: LocalFileStorage) -> None:
    """Scans the whole content including frontmatter, unlike
    `extract_wikilinks()` which splits it off. The asymmetry is deliberate: a
    frontmatter link counted there produced a phantom graph edge, while missing
    one here deletes a file, and a `cover:`/`banner:` property is ordinary
    Obsidian-plugin usage."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "cover.png").write_bytes(b"x")
    storage.write_page("Doc.md", '---\ncover: "![c](/assets/cover.png)"\n---\n\nbody\n', author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_counts_an_embed_reached_through_a_symlink_alias(storage: LocalFileStorage) -> None:
    """`list_asset_paths()` drops an in-vault symlink alias (the round-21
    duplicate guard), so the target index has no key for `![[mirror.png]]` --
    but `_asset_src()` still emits a literal `/assets/mirror.png` and
    `resolve_readable_path()` still serves the real bytes. The reader sees the
    image; the report used to call it deletable.

    Whether a file is in use is a question about REACHABILITY, so it is asked
    of the filesystem, through the same resolver the serving route uses."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir()
    (storage.root / "attachments" / "real.png").write_bytes(b"x")
    (storage.root / "mirror.png").symlink_to(storage.root / "attachments" / "real.png")
    storage.write_page("Doc.md", "![[mirror.png]]\n", author="alice")

    assert storage.list_asset_paths() == ["attachments/real.png"], "the alias is not listed -- that is the setup"
    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_follows_the_filesystems_own_case_rules(storage: LocalFileStorage, tmp_path: Path) -> None:
    """A camera writes `PHOTO.JPG` and a person types `![[photo.jpg]]`. On a
    case-insensitive volume that URL really is served, so the file is in use;
    on a case-sensitive one it 404s and the file really is an orphan. The
    report must agree with whichever filesystem it is running on, which is
    exactly what asking through `resolve_readable_path()` gets for free."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "diagram.PNG").write_bytes(b"x")
    storage.write_page("Doc.md", "![[diagram.png]]\n", author="alice")

    probe = tmp_path / "CaseProbe"
    probe.write_bytes(b"")
    case_insensitive = (tmp_path / "caseprobe").exists()

    orphans = storage.orphaned_assets().orphans

    if case_insensitive:
        assert orphans == [], "the embed's URL serves this file, so it is in use"
    else:
        assert orphans == ["diagram.PNG"], "the embed's URL 404s here, so the file really is unreferenced"


def test_orphaned_assets_sees_an_embed_inside_a_footnote_definition(storage: LocalFileStorage) -> None:
    """mistune parses a footnote definition's inline content and renders the
    embed normally, and this report has never depended on the extractors to
    notice: it reads the URLs the RENDERED page asks for.

    That independence is the point of the test, and it is what round 47
    changed around it. `extract_wikilinks()` used to blank definitions
    wholesale (round 44) and this docstring used to say that masking was
    "right for the graph and wrong here" -- both halves are now stale.
    Round 47 found the masking was wrong for the graph too (a live,
    rendered link inside a definition never became an edge) and made the
    extractor scan definitions, so nothing here is compensating for a mask
    any more. Keep the test: it pins that this report survives whatever the
    extractors do, which is the property that matters when the answer is
    read as "files you can delete"."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir()
    (storage.root / "attachments" / "chart.png").write_bytes(b"x")
    storage.write_page("Doc.md", "Revenue grew[^src]\n\n[^src]: Source: ![[chart.png]]\n", author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_sees_a_wikilink_embed_in_frontmatter(storage: LocalFileStorage) -> None:
    """`extract_wikilinks()` splits frontmatter off (round 26). A `banner:`
    property is ordinary Obsidian-plugin usage, and the same asymmetry applies:
    counting it wrongly costs a graph edge, missing it costs a file."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "photo.png").write_bytes(b"x")
    storage.write_page("Doc.md", '---\nbanner: "![[photo.png]]"\n---\n\nbody\n', author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_still_reports_a_genuinely_unreachable_embed(storage: LocalFileStorage) -> None:
    """The reachability fallback must not turn every embed into a keep-alive.
    A target that names nothing keeps nothing alive."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "lonely.png").write_bytes(b"x")
    storage.write_page("Doc.md", "![[nothing-here.png]]\n", author="alice")

    assert storage.orphaned_assets().orphans == ["lonely.png"]


@pytest.mark.parametrize(
    ("label", "body", "filename"),
    [
        ("reference style", "![alt][ref]\n\n[ref]: /assets/a/ref.png\n", "ref.png"),
        ("collapsed reference", "![c][]\n\n[c]: /assets/a/c.png\n", "c.png"),
        ("shortcut reference", "![s]\n\n[s]: /assets/a/s.png\n", "s.png"),
        ("balanced parens in path", "![a](/assets/a/x(1).png)\n", "x(1).png"),
        ("title after destination", '![a](/assets/a/t.png "cap")\n', "t.png"),
        ("image wrapped in a link", "[![a](/assets/a/n.png)](/wiki/Doc.md)\n", "n.png"),
        ("angle brackets with a space", "![a](</assets/a/sp ace.png>)\n", "sp ace.png"),
        ("inside a table cell", "| x |\n|---|\n| ![a](/assets/a/tb.png) |\n", "tb.png"),
        ("inside a blockquote", "> ![a](/assets/a/bq.png)\n", "bq.png"),
        ("inside a list item", "- ![a](/assets/a/li.png)\n", "li.png"),
        ("inside a footnote definition", "x[^f]\n\n[^f]: ![a](/assets/a/fn.png)\n", "fn.png"),
        ("percent-encoded space", "![a](/assets/a/p%20q.png)\n", "p q.png"),
        ("plain link to a pdf", "[d](/assets/a/doc.pdf)\n", "doc.pdf"),
    ],
)
def test_orphaned_assets_sees_every_markdown_syntax_the_renderer_displays(
    storage: LocalFileStorage,
    label: str,
    body: str,
    filename: str,
) -> None:
    """The table exists because matching TEXT kept losing to markdown.

    Three separate rounds of regex refinement each shipped with a different
    syntax unhandled -- reference-style definitions (written `[ref]: url`, so
    containing no `](` at all), collapsed references, and destinations with
    balanced parentheses. Every one of them rendered on the page while the
    report called the file deletable, which is the single outcome this feature
    exists to prevent.

    The fix was to stop matching text and ask mistune, so this table is also
    the standing check that the parser answer really does cover what the
    renderer draws. A new row costs a line; a missed row costs a file."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / filename).write_bytes(b"x")
    storage.write_page("Doc.md", body, author="alice")

    assert storage.orphaned_assets().orphans == [], label


def test_orphaned_assets_still_reports_when_nothing_points_anywhere(storage: LocalFileStorage) -> None:
    """Guard on the row above: widening what counts as a reference must not
    turn the report into one that never reports. A parser that found a link in
    every page would be just as useless as a regex that found none."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    for i in range(3):
        (storage.root / "a" / f"img{i}.png").write_bytes(b"x")
    storage.write_page("Doc.md", "![[img0.png]] and [a page](/wiki/Other.md)\n", author="alice")

    assert storage.orphaned_assets().orphans == ["a/img1.png", "a/img2.png"]


def test_orphaned_assets_sees_a_reference_style_image_in_a_footnote_definition(
    storage: LocalFileStorage,
) -> None:
    """Parsing with no plugins was justified as "more permissive, since those
    constructs degrade to paragraphs whose inline content is still parsed".
    True for tables and blockquotes; FALSE for footnotes, which is where it
    cost a file: without the plugin, `[^s]: ![chart][r]` is a LINK REFERENCE
    DEFINITION labelled `^s` whose destination swallows the image source whole,
    so the real URL vanishes. Both parses now run and are unioned."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "chart.png").write_bytes(b"x")
    storage.write_page("Doc.md", "x[^s]\n\n[^s]: ![chart][r]\n\n[r]: /assets/a/chart.png\n", author="alice")

    assert storage.orphaned_assets().orphans == []


@pytest.mark.parametrize(
    ("label", "body"),
    [
        ("interior parent segment", "![x](/assets/notes/../a/c.png)\n"),
        ("interior here segment", "![x](/assets/a/./c.png)\n"),
        ("wikilink with a leading dot-slash", "![[./a/c.png]]\n"),
    ],
)
def test_orphaned_assets_normalizes_dot_segments_the_way_a_browser_does(
    storage: LocalFileStorage, label: str, body: str
) -> None:
    """A browser applies RFC 3986 remove_dot_segments before it ever sends the
    request, so these URLs really are served -- while `_normalize_rel_path()`
    rejects an interior dot segment outright and the rejection was swallowed
    into "reaches nothing"."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "notes").mkdir(exist_ok=True)
    (storage.root / "a" / "c.png").write_bytes(b"x")
    storage.write_page("Doc.md", body, author="alice")

    assert storage.orphaned_assets().orphans == [], label


def test_orphaned_assets_still_reports_an_embed_that_normalizes_out_of_the_vault(
    storage: LocalFileStorage,
) -> None:
    """Guard on the fix above: a LEADING `..` survives normalization and must
    still be refused. That URL normalizes outside `/assets/` in the browser
    too, so the embed genuinely is broken and the file genuinely is unused."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "c.png").write_bytes(b"x")
    storage.write_page("Doc.md", "![x](/assets/../a/c.png)\n", author="alice")

    assert storage.orphaned_assets().orphans == ["a/c.png"]


def test_orphaned_assets_does_not_offer_to_delete_what_it_cannot_show(storage: LocalFileStorage) -> None:
    """An Obsidian Canvas is a document its owner is actively using, and
    `/assets/*` refuses to serve it. Putting it on a list a person reads as
    "safe to delete" is a category error, and this report only ever answers
    about attachments the wiki can actually render."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "Board.canvas").write_text("{}\n")
    (storage.root / "notes.txt").write_text("x\n")
    (storage.root / "archive.zip").write_bytes(b"x")
    (storage.root / "lonely.png").write_bytes(b"x")
    storage.write_page("Doc.md", "nothing\n", author="alice")

    report = storage.orphaned_assets()

    assert report.orphans == ["lonely.png"]
    assert report.assets == 1, "only showable attachments are counted as candidates"


def test_orphaned_assets_survives_an_attachment_replaced_mid_scan(storage: LocalFileStorage) -> None:
    """The identity map is sampled once, before the page loop. A file REPLACED
    by rename during the scan (git checkout, rsync, a sync daemon, Finder
    "Replace") gets a new inode, so an identity lookup afterwards finds
    nothing -- while the reference existed the whole time. An exact listed path
    is matched directly, before the filesystem is asked anything."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "hot.png").write_bytes(b"before")
    storage.write_page("Doc.md", "![x](/assets/a/hot.png)\n", author="alice")

    original = storage._asset_identity_map

    def replace_after_sampling(paths):
        sampled = original(paths)
        (storage.root / "a" / "tmp.png").write_bytes(b"after")
        os.replace(storage.root / "a" / "tmp.png", storage.root / "a" / "hot.png")
        return sampled

    storage._asset_identity_map = replace_after_sampling

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_does_not_swallow_a_broken_storage_into_an_empty_answer(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reachability fallback used to catch every `WikiStorageError`. A
    deployment-level failure -- a separately-mounted `.srcs` vanishing mid-scan
    -- would then report EVERY attachment as an orphan with `complete: true`,
    while every other route on the same storage correctly 500s. `complete`
    cannot catch it: reading page bodies never touches the history tree."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "c.png").write_bytes(b"x")
    # A target the index cannot resolve, so the reachability fallback -- the
    # code path with the except clause -- is actually the one exercised. An
    # exact listed URL is matched before the filesystem is consulted at all.
    storage.write_page("Doc.md", "![[alias.png]]\n", author="alice")

    def boom(_path: str):
        raise StorageMisconfiguredError

    monkeypatch.setattr(storage, "resolve_readable_path", boom)

    with pytest.raises(StorageMisconfiguredError):
        storage.orphaned_assets()


def test_asset_url_extraction_is_linear_in_input_size() -> None:
    """The angle-bracket branch used to scan to end-of-line at EVERY `](`,
    making a line of repeated `](<` quadratic -- 4.7s at 48KB, hours at this
    module's 20MB content ceiling, inside an unauthenticated GET. markup.py's
    own header records a round-13 fix for the same shape of bug."""
    import time  # noqa: PLC0415

    # 100KB and a 2s ceiling, chosen from measurement rather than taste: the
    # unbounded pattern costs 18.5s at this size against 0.10s bounded, so the
    # threshold sits ~20x above the healthy cost and ~9x below the broken one.
    # Larger inputs widen that gap but make the failure itself take a minute.
    hostile = "](<" * (100 * 1024 // 3)

    started = time.process_time()
    markup.extract_asset_urls(hostile)
    elapsed = time.process_time() - started

    assert elapsed < 2.0, f"100KB of hostile input took {elapsed:.1f}s -- the bound is gone"


@pytest.mark.parametrize(
    ("label", "body", "filename"),
    [
        ("reference-style image in a table cell", "| a |\n|---|\n| ![c][r] |\n\n[r]: /assets/a/x.png\n", "x.png"),
        ("relative destination climbing to /assets", "![d](../assets/a/x.png)\n", "x.png"),
        ("absolute URL on this origin", "![d](http://testserver/assets/a/x.png)\n", "x.png"),
        ("protocol-relative URL", "![d](//testserver/assets/a/x.png)\n", "x.png"),
        ("percent-encoded separators", "![a](/assets%2Fa%2Fx.png)\n", "x.png"),
        (
            "reference-style image nested sixteen lists deep",
            "".join("  " * i + "- \n" for i in range(16)) + "  " * 16 + "- ![c][r]\n\n[r]: /assets/a/x.png\n",
            "x.png",
        ),
    ],
)
def test_orphaned_assets_reads_what_the_page_actually_asks_for(
    storage: LocalFileStorage, label: str, body: str, filename: str
) -> None:
    """Each row is a syntax or URL form that reached the deletion list while the
    page displayed the file, found in the fourth review round.

    None of them are handled individually. References are read from the
    RENDERED page now, so a browser fetching the file IS the definition of it
    being in use -- which is why a table cell, a sixteen-deep list and a
    reference definition all arrive here as a plain `src` and need no rule of
    their own. The rows stay as the standing proof of that claim."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / filename).write_bytes(b"x")
    storage.write_page("Doc.md", body, author="alice")

    assert storage.orphaned_assets().orphans == [], label


def test_orphaned_assets_resolves_a_relative_destination_against_the_page_url(
    storage: LocalFileStorage,
) -> None:
    """`../assets/x.png` reaches the asset route from a ROOT page and does not
    from a nested one -- the browser resolves it against `/wiki/<path>`, and so
    does this. Getting it wrong in one direction deletes a file and in the
    other hides a real orphan, so both are pinned."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"x")
    (storage.root / "notes").mkdir(exist_ok=True)

    storage.write_page("Root.md", "![d](../assets/a/x.png)\n", author="alice")
    assert storage.orphaned_assets().orphans == [], "from /wiki/Root.md this reaches /assets/a/x.png"

    storage.delete_page("Root.md", author="alice")
    storage.write_page("notes/Deep.md", "![d](../assets/a/x.png)\n", author="alice")
    assert storage.orphaned_assets().orphans == ["a/x.png"], "from /wiki/notes/ it resolves to /wiki/assets/"


def test_orphaned_assets_does_not_let_an_offsite_image_pin_a_local_file(storage: LocalFileStorage) -> None:
    """Reading rendered URLs must not collapse into "any URL keeps anything"."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"x")
    storage.write_page("Doc.md", "![ext](https://example.com/logo.png)\n", author="alice")

    assert storage.orphaned_assets().orphans == ["a/x.png"]


def test_orphaned_assets_keeps_both_sides_of_an_ambiguous_embed(storage: LocalFileStorage) -> None:
    """The one thing rendering cannot answer. D4 has the renderer refuse to
    choose, so it emits a literal `/assets/dup.png` reaching neither file --
    and reading only rendered URLs would put two files a page is displaying on
    a deletion list. `asset_candidates()` is unioned in for exactly this."""
    storage.root.mkdir(parents=True, exist_ok=True)
    for folder in ("a", "b"):
        (storage.root / folder).mkdir(exist_ok=True)
        (storage.root / folder / "dup.png").write_bytes(b"x")
    (storage.root / "lonely.png").write_bytes(b"x")
    storage.write_page("Doc.md", "![[dup.png]]\n", author="alice")

    assert storage.orphaned_assets().orphans == ["lonely.png"]


def test_orphaned_assets_still_sees_a_destination_the_renderer_does_not_emit(
    storage: LocalFileStorage,
) -> None:
    """The raw-text sweep stays as a net under the rendered answer. A
    destination inside a code fence is never emitted, so rendering alone would
    not see it -- counting it is over-retention, which is the harmless
    direction, and it is the only cover if the renderer ever changes."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"x")
    storage.write_page("Doc.md", "```\n![a](/assets/a/x.png)\n```\n", author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_degrades_when_one_page_cannot_be_rendered(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading references from the rendered page introduced a failure mode the
    text-based version did not have: a render that raises.

    Both wrong answers are closed. Letting it propagate would take the whole
    report down over one bad file, and treating a failed render as "no
    references here" would put every attachment that page uses on a deletion
    list. It degrades to the raw-text sweeps and reports itself incomplete."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"x")
    storage.write_page("Good.md", "nothing here\n", author="alice")
    storage.write_page("Bad.md", "![b](/assets/a/x.png)\n", author="alice")

    real = render.render_page_html

    def explode_on_bad(body, known_paths, **kwargs):
        if "/assets/a/x.png" in body:
            raise RuntimeError("simulated renderer failure")
        return real(body, known_paths, **kwargs)

    monkeypatch.setattr(render, "render_page_html", explode_on_bad)

    report = storage.orphaned_assets()

    assert report.unscanned == ["Bad.md"]
    assert report.complete is False
    assert report.orphans == [], "the raw-text net still saw the reference"


def test_orphaned_assets_renders_transclusion_the_way_the_reader_sees_it(storage: LocalFileStorage) -> None:
    """A relative destination inside a transcluded note resolves against the
    HOST page's URL, because that is the page the browser is on.

    The scan used to render without an embed context, so the host showed a link
    where the reader sees an embedded note, and the note's own scan resolved
    `../assets/...` against the note's URL instead -- reporting an image the
    reader is looking at as unreferenced."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir(exist_ok=True)
    (storage.root / "notes").mkdir(exist_ok=True)
    (storage.root / "attachments" / "shot.png").write_bytes(b"x")
    storage.write_page("notes/gallery.md", "![shot](../assets/attachments/shot.png)\n", author="alice")
    storage.write_page("index.md", "![[notes/gallery.md]]\n", author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_does_not_deadlock_on_a_self_transcluding_page(storage: LocalFileStorage) -> None:
    """Transclusion reads pages, and the page lock is not reentrant. The scan
    renders OUTSIDE the lock for exactly this reason; pinning it because the
    failure would be a hang rather than an error."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"x")
    storage.write_page("Loop.md", "![[Loop]]\n\n![[x.png]]\n", author="alice")

    assert storage.orphaned_assets().orphans == []


@pytest.mark.parametrize("climb", ["../", "../../", "../../../"])
def test_orphaned_assets_clamps_a_destination_that_climbs_past_the_root(storage: LocalFileStorage, climb: str) -> None:
    """`urljoin` on a base with no authority does NOT apply RFC 3986 §5.2.4's
    rule that leftover `..` segments are discarded -- it returns a relative
    string, which then fails the `/assets/` test. A browser clamps at the root
    and fetches the file. The base carries a dummy host so every depth agrees."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"x")
    storage.write_page("pg.md", f"![shot]({climb}assets/a/x.png)\n", author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_skips_rendering_a_page_too_large_to_be_worth_it(storage: LocalFileStorage) -> None:
    """Rendering is unbounded work driven by page CONTENT, and the aggregate
    budget bounds bytes READ rather than what those bytes cost -- a 2MB page of
    pathological markup measured 86 seconds inside an unauthenticated GET. Over
    the gate the page keeps its raw-text sweeps and is reported `unscanned`,
    which is the same degrade the method already uses elsewhere."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"x")
    storage.write_page("Big.md", "![a](/assets/a/x.png)\n" + "x" * (_MAX_ORPHAN_RENDER_BYTES + 1), author="alice")

    report = storage.orphaned_assets()

    assert report.unscanned == ["Big.md"]
    assert report.complete is False
    assert report.orphans == [], "the raw-text net still saw the reference"


def test_orphaned_assets_does_not_pin_a_file_an_unambiguous_embed_never_reaches(
    storage: LocalFileStorage,
) -> None:
    """Unioning every same-suffix candidate is only right when resolution
    actually FAILS. `![[dup.png]]` with a root `dup.png` present resolves to
    that one -- the renderer emits it and the browser fetches it -- so keeping
    `a/dup.png` alive too would mean the report could never name a file no page
    can reach."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "dup.png").write_bytes(b"x")
    (storage.root / "a" / "dup.png").write_bytes(b"y")
    storage.write_page("Doc.md", "![[dup.png]]\n", author="alice")

    assert storage.orphaned_assets().orphans == ["a/dup.png"]


def test_orphaned_assets_undoes_html_escaping_in_a_destination(storage: LocalFileStorage) -> None:
    """The renderer escapes `&` into `&amp;` inside an attribute, so a path
    compared without undoing that matches nothing. Written as a reference-style
    destination on purpose: the raw-text net needs `](` and finds none here, so
    this one `unescape` call is the only thing covering the case."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "a&b.png").write_bytes(b"x")
    storage.write_page("Doc.md", "| c |\n|---|\n| ![c][r] |\n\n[r]: /assets/a/a&b.png\n", author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_sees_a_plain_markdown_link_to_an_attachment(storage: LocalFileStorage) -> None:
    """`href`, not just `src`. A reference-style LINK to a PDF carries no `](`
    for the raw-text net, so dropping href from the attribute list would put a
    file the page links to on a deletion list."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "doc.pdf").write_bytes(b"x")
    storage.write_page("Doc.md", "see [the spec][s]\n\n[s]: /assets/a/doc.pdf\n", author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_normalizes_dot_segments_from_an_absolute_url(storage: LocalFileStorage) -> None:
    """`urljoin` leaves dot segments in place when the destination carries a
    scheme and host, so this reaches `_note_asset_reference`'s normpath branch
    through the RENDERED path rather than only the raw-text net."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "notes").mkdir(exist_ok=True)
    (storage.root / "a" / "hot.png").write_bytes(b"x")
    storage.write_page("Doc.md", "![y](https://cdn.example.com/assets/notes/../a/hot.png)\n", author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_resolves_a_transclusion_written_as_an_alias(storage: LocalFileStorage) -> None:
    """The scan's docstring claimed it rendered "exactly as routers/views.py
    does" while not passing the alias index that view passes. So a note
    transcluded by its declared alias was never expanded, and an image the
    reader is looking at on the host page was reported deletable.

    Step 6 started actively teaching agents to write alias-form links, which is
    what made an already-latent gap something the wiki invites."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir(exist_ok=True)
    (storage.root / "notes").mkdir(exist_ok=True)
    (storage.root / "attachments" / "shot.png").write_bytes(b"x")
    storage.write_page(
        "notes/gallery.md",
        '---\naliases: ["Gallery"]\n---\n\n![shot](../assets/attachments/shot.png)\n',
        author="alice",
    )
    storage.write_page("index.md", "![[Gallery]]\n", author="alice")

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_expands_transclusion_within_budget(storage: LocalFileStorage) -> None:
    """The reference here lives ONLY inside the transcluded note, so finding it
    proves the note was actually expanded.

    An earlier version of this test put the reference in the host's own raw
    text, where the raw-text sweep found it whether or not transclusion ran at
    all -- it passed with the budget machinery deleted outright."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir(exist_ok=True)
    (storage.root / "notes").mkdir(exist_ok=True)
    (storage.root / "attachments" / "shot.png").write_bytes(b"x")
    storage.write_page("notes/gallery.md", "![shot](../assets/attachments/shot.png)\n", author="alice")
    storage.write_page("host.md", "![[notes/gallery.md]]\n", author="alice")

    report = storage.orphaned_assets()

    assert report.orphans == []
    assert report.complete is True


def test_orphaned_assets_says_so_when_transclusion_exhausts_its_budget(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The per-page render gate weighs a page's OWN bytes, which bounds nothing
    once transclusion is on: embedded notes are read by the renderer, never
    touching the aggregate scan budget, and MAX_EMBED_DEPTH limits depth rather
    than breadth. So the budget is scan-wide.

    Exhaustion must be LOUD. Returning empty content for later embeds leaves
    each host rendering "successfully" while missing every reference its notes
    hold, and the report says complete:true -- the exact failure the narrowed
    exception in `_embed_source_for_scan` exists to prevent, arriving by
    another door.

    The budget is monkeypatched small rather than exhausted with a few hundred
    real pages: the property under test is what happens AT exhaustion, and a
    fixture big enough to reach 8MB made this the slowest test in the suite
    while pinning nothing extra.

    50, not something smaller than the 40-byte note itself (round 46): the
    embed reader now checks a candidate's SIZE against the remaining budget
    BEFORE reading it (`_embed_source_for_scan`'s own `stat()`-first fix), so
    a budget too small for even one read would raise on `a-host.md` too and
    never exercise the transition this test is actually about."""
    monkeypatch.setattr("moziwiki.storage.local._MAX_ORPHAN_EMBED_BYTES", 50)

    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir(exist_ok=True)
    (storage.root / "notes").mkdir(exist_ok=True)
    (storage.root / "attachments" / "shot.png").write_bytes(b"x")
    # The reference lives ONLY inside the note, reachable only by expanding it.
    # 40 bytes: fits once in the 50-byte budget (leaving 10), not twice.
    storage.write_page("notes/gallery.md", "![shot](../assets/attachments/shot.png)\n", author="alice")
    # Two hosts, so the transition is what is tested: the first spends the
    # budget down to a remainder too small for the SAME note's own size, and
    # the second meets that remainder already too small to read. A single
    # host would pass on its first read and never exercise the raise.
    storage.write_page("a-host.md", "![[notes/gallery.md]]\n", author="alice")
    storage.write_page("z-host.md", "![[notes/gallery.md]]\n", author="alice")

    report = storage.orphaned_assets()

    assert report.complete is False, "a report missing references must never claim to be complete"
    assert report.unscanned == ["z-host.md"], "and must name the page whose embeds it lost"


def test_orphaned_assets_stops_reading_embeds_once_the_budget_is_gone(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counts the actual reads, because asserting on the report alone passed
    with the budget check and its decrement deleted outright."""
    monkeypatch.setattr("moziwiki.storage.local._MAX_ORPHAN_EMBED_BYTES", 40)

    storage.root.mkdir(parents=True, exist_ok=True)
    storage.write_page("Note.md", "x" * 30 + "\n", author="alice")
    for i in range(12):
        storage.write_page(f"H{i:02}.md", "![[Note]]\n", author="alice")

    reads: list[str] = []
    real = storage.read_page

    def counting(path: str):
        reads.append(path)
        return real(path)

    monkeypatch.setattr(storage, "read_page", counting)

    storage.orphaned_assets()

    note_reads = reads.count("Note.md")
    assert note_reads <= 3, f"the budget should stop this after a couple of reads, saw {note_reads}"


def test_orphaned_assets_never_reads_a_single_embed_too_big_for_the_budget(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The budget used to be checked BEFORE reading but only DECREMENTED
    after, so nothing bounded the size of a single read: a note bigger than
    the entire remaining budget was still read whole into memory before the
    decrement ever got a chance to notice the overrun (round 46). `read_page`
    is monkeypatched to prove the read itself never happens, not just that
    the report ends up incomplete -- a fixture actually large enough to
    matter would make this the slowest test in the suite for no extra
    coverage."""
    monkeypatch.setattr("moziwiki.storage.local._MAX_ORPHAN_EMBED_BYTES", 10)

    storage.root.mkdir(parents=True, exist_ok=True)
    storage.write_page("Note.md", "x" * 100 + "\n", author="alice")  # far over the 10-byte budget
    storage.write_page("Host.md", "![[Note]]\n", author="alice")

    reads: list[str] = []
    real = storage.read_page

    def counting(path: str):
        reads.append(path)
        return real(path)

    monkeypatch.setattr(storage, "read_page", counting)

    report = storage.orphaned_assets()

    assert "Note.md" not in reads, "a single oversized embed must be rejected by size, never read"
    assert report.complete is False


def test_orphaned_assets_does_not_hide_a_broken_deployment_behind_an_embed(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The embed reader caught every WikiStorageError, so a deployment-level
    failure while reading an embedded note let the host page render
    "successfully" without any of that note's references -- and be reported
    `complete: true`. Its sibling `_assets_reachable_from` documents exactly
    this reasoning for its own except clause."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"y")
    storage.write_page("Note.md", "![[x.png]]\n", author="alice")
    storage.write_page("Host.md", "![[Note]]\n", author="alice")

    real_read = storage.read_page

    def fail_on_note(path: str):
        if path == "Note.md":
            raise StorageMisconfiguredError
        return real_read(path)

    monkeypatch.setattr(storage, "read_page", fail_on_note)

    report = storage.orphaned_assets()

    assert report.complete is False, "a broken deployment must not read as a clean answer"
    assert "Host.md" in report.unscanned


def test_orphaned_assets_bounds_a_page_that_embeds_its_own_sections(storage: LocalFileStorage) -> None:
    """The byte budget cannot see this shape at all. A same-document
    `![[#Heading]]` is served from the page already in hand and never reaches
    the source callable, so nothing was decremented -- and expansion is
    quadratic in the number of them. Measured before the expansion bound: a
    21KB page took 4 seconds and 198MB with the byte budget completely
    untouched, inside an unauthenticated GET."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"y")
    body = "# H\n\n" + ("filler " * 300) + "\n\n" + ("![[#H]]\n" * 60) + "\n![[x.png]]\n"
    storage.write_page("Self.md", body, author="alice")

    started = time.process_time()
    report = storage.orphaned_assets()
    elapsed = time.process_time() - started

    assert report.orphans == [], "the attachment is still seen"
    assert elapsed < 1.0, f"a {len(body)}-byte page took {elapsed:.1f}s -- the expansion bound is gone"


def test_orphaned_assets_builds_each_target_index_once_for_the_whole_scan(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rendering every page in the vault rebuilt both target indexes per page,
    and then per EMBED once transclusion was on -- the round-16 complexity bug
    reappearing two layers up. `prebuilt_indexes` exists to stop that and had no
    test: removing it from either call site left the suite green."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"y")
    storage.write_page("Note.md", "![[x.png]]\n", author="alice")
    for i in range(25):
        storage.write_page(f"P{i:02}.md", "![[Note]]\n", author="alice")

    builds = []
    real = markup.build_target_index
    counting = lambda paths: builds.append(len(paths)) or real(paths)  # noqa: E731
    # BOTH names: render.py imported the function directly, so patching only the
    # markup module leaves the render path using the original and the test
    # passes with prebuilt_indexes removed.
    monkeypatch.setattr(markup, "build_target_index", counting)
    monkeypatch.setattr("moziwiki.render.build_target_index", counting)

    storage.orphaned_assets()

    # Two for the scan itself (pages and assets). Anything proportional to the
    # page or embed count means an index is being rebuilt inside the render.
    assert len(builds) <= 4, f"index built {len(builds)}x for 26 pages -- prebuilt_indexes is not reaching the render"


def test_orphaned_assets_matches_a_url_against_a_differently_composed_filename(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extraction NFC-normalizes; `list_asset_paths()` returns the bytes the
    filesystem gave it, deliberately. A file saved NFD -- which is what macOS
    writes, and Korean filenames make that ordinary here -- therefore never
    meets the extracted URL as a STRING.

    On APFS the filesystem rescued it, which is why this went unnoticed. ext4 is
    what this app deploys onto, and there the rescue is absent: the reachability
    fallback is disabled here to reproduce that platform, because a Korean vault
    authored on a Mac and synced into a Linux container is this deployment's
    ordinary case, not an exotic one."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir(exist_ok=True)
    on_disk = unicodedata.normalize("NFD", "도표.png")
    typed = unicodedata.normalize("NFC", "도표.png")
    assert on_disk != typed  # sanity
    (storage.root / "attachments" / on_disk).write_bytes(b"x")
    storage.write_page("Doc.md", f"![a](/assets/attachments/{typed})\n", author="alice")

    monkeypatch.setattr(storage, "_assets_reachable_from", lambda candidate, identity: set())

    assert storage.orphaned_assets().orphans == []


def test_orphaned_assets_credits_both_files_that_collide_under_nfc_normalization(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two distinct on-disk files CAN share one NFC-normalized form on a
    composition-preserving filesystem (ext4, this app's deployment target) --
    not reproducible on THIS suite's own macOS/APFS, which silently merges
    two differently-composed spellings of one name into a single directory
    entry (confirmed: writing both an NFC and an NFD form of the same name
    here leaves exactly one file on disk, the same platform gap the test
    above documents). The collision is forced instead by faking what
    `unicodedata.normalize` reports for these specific paths, so the dict
    logic itself is exercised regardless of what this filesystem allows.

    Crediting only ONE twin -- what a single-path `dict` used to do,
    silently keeping whichever path happened to iterate last -- risks
    calling the genuinely-referenced twin an orphan. Every candidate must
    count, the same rule `asset_candidates()` already applies to a
    same-basename ambiguous embed elsewhere in this file (round 46)."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir(exist_ok=True)
    (storage.root / "attachments" / "twin-a.png").write_bytes(b"a")
    (storage.root / "attachments" / "twin-b.png").write_bytes(b"b")
    # A THIRD name -- not itself listed -- so the reference cannot match
    # `listed` exactly or by normpath, and must fall all the way through to
    # the NFC lookup this test targets.
    storage.write_page("Doc.md", "![x](/assets/attachments/reference.png)\n", author="alice")

    real_normalize = unicodedata.normalize
    collided = {"attachments/twin-a.png", "attachments/twin-b.png", "attachments/reference.png"}

    def colliding_normalize(form: str, value: str) -> str:
        if form == "NFC" and value in collided:
            return "attachments/COLLISION.png"
        return real_normalize(form, value)

    monkeypatch.setattr("moziwiki.storage.local.unicodedata.normalize", colliding_normalize)

    report = storage.orphaned_assets()

    assert report.orphans == [], "neither twin may be called unused when the reference could mean either"


def test_orphaned_assets_says_so_when_a_render_exceeds_its_expansion_cap(
    storage: LocalFileStorage,
) -> None:
    """The expansion cap was added to stop a page embedding its own sections
    from costing seconds, and it returned an in-place notice -- so the render
    "succeeded", the page was not marked unscanned, and complete stayed true
    while every embed past the cap went unread.

    That is the exact state the byte budget was made to raise for, in the same
    commit. The reference here lives only in a note reached AFTER the cap, and
    resolves only from the host page, so nothing else can find it."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir(exist_ok=True)
    (storage.root / "notes").mkdir(exist_ok=True)
    (storage.root / "attachments" / "shot.png").write_bytes(b"x")
    storage.write_page("Filler.md", "nothing\n", author="alice")
    storage.write_page("notes/gallery.md", "![shot](../assets/attachments/shot.png)\n", author="alice")
    storage.write_page(
        "host.md",
        "![[Filler]]\n" * (_MAX_ORPHAN_EMBED_EXPANSIONS + 50) + "![[notes/gallery.md]]\n",
        author="alice",
    )

    report = storage.orphaned_assets()

    assert report.complete is False
    assert report.unscanned == ["host.md"]


def test_orphaned_assets_treats_a_page_that_vanished_mid_scan_as_unscanned(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page gone between the snapshot and its read used to be skipped on the
    reasoning that a deleted page cannot hide a reference. True of a DELETE and
    false of a RENAME: the renamed page still holds every reference it had,
    under a name the snapshot does not contain, so it is scanned under neither.
    Nothing here can tell the two apart, so it takes the conservative one."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"y")
    storage.write_page("zzz.md", "![shot](/assets/a/x.png)\n", author="alice")
    storage.write_page("Other.md", "nothing\n", author="alice")

    real = storage.list_page_paths

    def snapshot_then_rename():
        paths = real()
        os.rename(storage.root / "zzz.md", storage.root / "renamed.md")
        return paths

    monkeypatch.setattr(storage, "list_page_paths", snapshot_then_rename)

    report = storage.orphaned_assets()

    assert report.complete is False, "its references were never read under either name"
    assert report.unscanned == ["zzz.md"]


def test_orphaned_assets_marks_an_ordinary_deleted_page_unscanned_too(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deliberately conservative (round 46): nothing here distinguishes an
    ordinary DELETE, which really cannot be hiding a reference, from the
    RENAME the test above guards against -- both look identical from here, a
    page gone from under the name the snapshot recorded. So both are marked
    unscanned, even though for a plain delete the answer would in fact still
    have been complete. Pinned explicitly because the reasoning above had a
    test only for the rename shape; an ordinary delete never had its own."""
    storage.root.mkdir(parents=True, exist_ok=True)
    storage.write_page("zzz.md", "nothing\n", author="alice")
    storage.write_page("Other.md", "nothing\n", author="alice")

    real = storage.list_page_paths

    def snapshot_then_delete():
        paths = real()
        os.remove(storage.root / "zzz.md")
        return paths

    monkeypatch.setattr(storage, "list_page_paths", snapshot_then_delete)

    report = storage.orphaned_assets()

    assert report.complete is False, "conservative by design -- see the rename case above"
    assert report.unscanned == ["zzz.md"]


def test_orphaned_assets_marks_the_host_unscanned_when_an_embedded_note_vanishes_mid_scan(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The outer loop above already marks a vanished PAGE unscanned for this
    exact delete/rename ambiguity. Before this fix, the identical race for an
    EMBEDDED page took a different, silent path: `_embed_source_for_scan`
    swallowed `PageNotFoundError` as an ordinary "this embed cannot be read"
    -- correct for a target that never existed (that case is handled earlier,
    by `_embed_source_body`'s own "Page not created yet" branch, and never
    reaches here) but wrong for a target that DID exist in this scan's own
    snapshot and vanished since: the host page rendered "successfully" with
    an in-place notice, was never marked unscanned, and every reference the
    vanished note held went missing from a report that still claimed
    `complete: true` (round 46)."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "a").mkdir(exist_ok=True)
    (storage.root / "a" / "x.png").write_bytes(b"y")
    # The reference lives ONLY inside the embedded note.
    storage.write_page("Note.md", "![shot](/assets/a/x.png)\n", author="alice")
    storage.write_page("Host.md", "![[Note]]\n", author="alice")

    real = storage.list_page_paths

    def snapshot_then_delete():
        paths = real()
        os.remove(storage.root / "Note.md")
        return paths

    monkeypatch.setattr(storage, "list_page_paths", snapshot_then_delete)

    report = storage.orphaned_assets()

    assert report.complete is False, "the host lost every reference the vanished note held"
    assert report.unscanned == ["Host.md", "Note.md"]


def test_orphaned_assets_rescues_a_url_only_the_filesystem_can_resolve(storage: LocalFileStorage) -> None:
    """The reachability fallback had tests only in wikilink form, which takes a
    different branch. The very first finding of this whole review was a plain
    markdown URL, and the URL branch's filesystem rescue was the one part left
    unguarded -- so removing it left the suite green."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "attachments").mkdir(exist_ok=True)
    (storage.root / "attachments" / "real.png").write_bytes(b"x")
    (storage.root / "alias.png").symlink_to(storage.root / "attachments" / "real.png")
    storage.write_page("Doc.md", "![a](/assets/alias.png)\n", author="alice")

    assert storage.list_asset_paths() == ["attachments/real.png"], "the alias is not listed -- the setup"
    assert storage.orphaned_assets().orphans == []


def test_alias_index_does_not_return_a_partial_answer_on_a_broken_deployment(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The alias index swallowed every WikiStorageError, so a deployment-level
    failure while reading one page dropped that page's aliases and returned an
    index that looks complete.

    That is worse than it sounds now that the orphan scan RENDERS with this
    index: a link written in alias form stops resolving, an aliased
    transclusion is never expanded, and an attachment reached only through it
    is reported deletable with complete:true. A partial answer no caller can
    tell apart from a correct one is the failure the whole report is built to
    avoid."""
    storage.write_page("System-Overview.md", '---\naliases: ["System Overview"]\n---\nx\n', author="alice")

    def boom(_path: str):
        raise StorageMisconfiguredError

    monkeypatch.setattr(storage, "read_page", boom)

    with pytest.raises(StorageMisconfiguredError):
        storage.alias_index()()


def test_alias_index_memoizes_a_broken_deployment_instead_of_retrying_it(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare `functools.cache` -- what this thunk used to be built on --
    never memoizes a RAISED call, only a returned one. `orphaned_assets()`
    shares ONE thunk across its whole scan, so every page after the first
    that needed alias fallback re-ran the entire `list_page_paths()` +
    `read_page()` walk from scratch, hit the identical failure, and raised
    again -- this method's own docstring claims repeated calls within one
    request are free, and before this fix that was false exactly when it
    mattered most: while a deployment was already broken (round 46)."""
    storage.write_page("A.md", "x\n", author="alice")
    storage.write_page("B.md", "x\n", author="alice")

    calls: list[int] = []
    real_list = storage.list_page_paths

    def counting_list():
        calls.append(1)
        return real_list()

    def boom(_path: str):
        raise StorageMisconfiguredError

    monkeypatch.setattr(storage, "list_page_paths", counting_list)
    monkeypatch.setattr(storage, "read_page", boom)

    thunk = storage.alias_index()
    with pytest.raises(StorageMisconfiguredError):
        thunk()
    with pytest.raises(StorageMisconfiguredError):
        thunk()

    assert calls == [1], "the second call re-walked list_page_paths() instead of reusing the cached failure"


def test_alias_index_replaying_a_cached_failure_does_not_grow_its_traceback(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Caching the SAME exception instance (round 46, the test above) has a
    trap of its own: a bare `raise cached` on every replay APPENDS the
    current frame onto that instance's own `__traceback__` chain, because
    Python never resets it just for being raised again -- confirmed
    empirically, five replays through one wrapper frame reached eleven
    accumulated frames. Left unguarded, a long-running orphan scan against a
    broken deployment would grow one exception's traceback by a frame (and
    keep every one of those frames' locals -- including the partial `pages`
    list from the original failed walk -- alive) for every remaining page
    needing alias fallback, then log that ever-growing chain via
    `_render_for_scan`'s `logger.exception()` once per page."""
    storage.write_page("A.md", "x\n", author="alice")

    def boom(_path: str):
        raise StorageMisconfiguredError

    monkeypatch.setattr(storage, "read_page", boom)

    thunk = storage.alias_index()

    def call_through_a_wrapper() -> None:
        thunk()

    def frame_count(exc: BaseException) -> int:
        n = 0
        tb = exc.__traceback__
        while tb is not None:
            n += 1
            tb = tb.tb_next
        return n

    # Measured INSIDE the loop, at each catch -- the cached instance is the
    # SAME object every time (asserted below), so comparing its frame count
    # after the fact against itself would trivially always match; only a
    # reading taken at each individual catch point can show growth.
    counts: list[int] = []
    seen: list[StorageMisconfiguredError] = []
    for _ in range(5):
        try:
            call_through_a_wrapper()
        except StorageMisconfiguredError as exc:
            seen.append(exc)
            counts.append(frame_count(exc))

    assert all(exc is seen[0] for exc in seen), "expected the same cached instance every time"
    # The FIRST call's traceback runs through build()'s own failing attempt
    # (deeper: list_page_paths()/read_page()) and is expectedly different in
    # shape from every REPLAY, which all raise from the same one-line "cache
    # says no" branch -- so only the replays (index 1 on) need to agree with
    # each other; growth would show up as each one being bigger than the last.
    replay_counts = counts[1:]
    assert len(set(replay_counts)) == 1, f"traceback frame count grew across replays: {counts}"


# -- round 47 ---------------------------------------------------------------


def test_move_page_does_not_self_deadlock_on_two_compositions_of_one_directory(
    storage: LocalFileStorage,
) -> None:
    """`_locked_for_write_all()` deduplicated its prefix set by RAW string
    while `_lock_for()` keys its table on NFC (round 16, so two
    compositions of one page name share one lock).

    So two canonically-equivalent spellings of a directory both survived
    the `set()` and then resolved to the SAME non-reentrant lock, which
    `ExitStack` took twice in one thread -- exactly the self-deadlock the
    method's own docstring calls impossible, and `move_page()`'s
    `source == dest` guard is raw string equality, so it does not stop it.
    The existing sibling-prefix guard only ever uses byte-identical
    prefixes.

    A Korean vault is the realistic trigger: the listing hands out the
    on-disk NFD spelling while the client sends back NFC.

    BOTH spellings of the directory are created out of band first -- added
    in round 47's second pass, when `_check_no_directory_composition_twin()`
    landed. Without it this move CREATES the second folder, which that gate
    now refuses on a composition-preserving filesystem, and the test failed
    on ext4 for a reason that has nothing to do with locking. Pre-creating
    them keeps the subject exactly intact: both spellings are still distinct
    strings in `_locked_for_write_all()`'s prefix set and still fold to one
    `_lock_for()` key, which is the entire trigger -- while making the move
    an ordinary write into an ALREADY-twinned vault, which this storage
    deliberately keeps working. `exist_ok=True` because on a FOLDING
    filesystem the second `mkdir` is the first directory again.
    """
    nfd = unicodedata.normalize("NFD", "노트")
    nfc = unicodedata.normalize("NFC", "노트")
    assert nfd != nfc, "test needs two distinct spellings of one name"
    storage.write_page(f"{nfd}/가.md", "a\n", author="m")
    (storage.root / nfc).mkdir(parents=True, exist_ok=True)

    done = threading.Event()

    def move() -> None:
        storage.move_page(f"{nfd}/가.md", f"{nfc}/나.md", author="m")
        done.set()

    thread = threading.Thread(target=move, daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert done.is_set(), "move_page self-deadlocked on two compositions of one directory"


def test_a_symlink_cannot_launder_a_control_character_into_the_resolved_path(
    storage: LocalFileStorage,
) -> None:
    """Round 28 re-applied the reserved-namespace check to the RESOLVED
    identity but left the control-character check applied only to the
    literal client-supplied string.

    So an ordinary non-escaping internal symlink -- `_normalize_rel_path`'s
    own "artifact of many sync tools" -- whose TARGET name carries a
    control character laundered it into the identity every downstream path
    is built from. `_history_fs_path()` then yields a string containing
    `\\n`, which `SimpleRCS.__init__` treats as literal RCS CONTENT rather
    than a path: no `.srcs` is ever created, so history stays empty
    forever and `commit()`'s return value -- served verbatim as the public
    `ETag` -- comes back carrying the server's absolute filesystem path.
    """
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "targ\net.md").write_text("hello\n", encoding="utf-8")
    (storage.root / "link.md").symlink_to("targ\net.md")

    with pytest.raises(InvalidPagePathError):
        storage._normalize_rel_path("link.md")
    with pytest.raises(InvalidPagePathError):
        storage.read_page("link.md")


def test_a_crlf_page_does_not_capture_a_phantom_external_edit(
    storage: LocalFileStorage,
) -> None:
    """`_capture_out_of_band_content()` read the live file in `read_text()`'s
    DEFAULT universal-newline mode, which collapses `\\r\\n` to `\\n`, and
    compared that against `rcs.checkout()`, which returns HEAD
    untranslated. For any page whose bytes contain `\\r` the two could
    never be equal, so every write after the first fabricated an
    `(external edit)` version -- into the page history AND the wiki-wide
    recent-changes feed -- describing an edit by a person who does not
    exist, forever.

    `test_a_write_to_an_undrifted_page_captures_nothing` names exactly this
    property but only ever uses LF content.
    """
    for body in ("a\r\nb\r\nc\r\n", "a\r\nB\r\nc\r\n", "a\r\nC\r\nc\r\n"):
        storage.write_page("p.md", body, author="alice")

    authors = [entry.author for entry in storage.get_history("p.md")]
    assert authors == ["alice", "alice", "alice"], authors

    # A REAL out-of-band edit must still be caught -- this must not have
    # been fixed by making the drift test blind.
    (storage.root / "p.md").write_text("edited outside\n", encoding="utf-8")
    storage.write_page("p.md", "a\nD\nc\n", author="alice")
    assert "(external edit)" in [entry.author for entry in storage.get_history("p.md")]


def test_every_version_of_a_crlf_page_reconstructs_to_what_was_committed(
    storage: LocalFileStorage,
) -> None:
    """SimpleRCS's reverse delta cannot represent a `\\r`: it stores each
    payload line with `rstrip("\\n")` (leaving a trailing `\\r`), joins the
    script with `"\\n"`, and re-splits it with `splitlines()`, which breaks
    on `\\r` too.

    `get_version()` therefore answered 200 with content that was never
    committed, and for a bare `\\r` it returned ANOTHER VERSION's text --
    silently, with no exception for any of its corruption guards to catch.
    Folding `\\r` on the way into history (`_without_cr`) is what makes the
    chain reconstructible; see that helper's docstring for why the fold,
    not byte-fidelity, is the resolvable half.
    """
    for body in ("a\r\nb\r\nc\r\n", "a\r\nB\r\nc\r\n", "a\r\nC\r\nc\r\n"):
        storage.write_page("n.md", body, author="alice")
    assert [storage.get_version("n.md", v).content for v in ("1.0", "1.1", "1.2")] == [
        "a\nb\nc\n",
        "a\nB\nc\n",
        "a\nC\nc\n",
    ]

    # The bare-CR shape, which used to hand back version 1.1's content as 1.0.
    for body in ("a\rb\nc\n", "a\rB\nc\n"):
        storage.write_page("q.md", body, author="bo")
    assert storage.get_version("q.md", "1.0").content == "a\nb\nc\n"

    # Disk and history stay in agreement, which is what external_changes(),
    # reconcile() and the capture path all rest on.
    assert (storage.root / "n.md").read_bytes() == b"a\nC\nc\n"
    assert storage.read_page("n.md").content == "a\nC\nc\n"


@pytest.mark.parametrize(
    "pre_fold_bodies",
    [["a\r\nb\r\n", "a\r\nB\r\n"], ["a\rb\nc\n", "a\rB\nc\n"]],
    ids=["crlf", "bare-cr"],
)
def test_a_history_written_before_the_carriage_return_fold_is_refused_whole(
    storage: LocalFileStorage,
    pre_fold_bodies: list[str],
) -> None:
    """A `.srcs` written before round 47 can still hold `\\r`, and nothing
    can recover the right bytes from such a chain -- the information is not
    in the file. What this must NOT do is keep answering 200 with another
    version's content.

    EVERY version, and `diff_versions()` too (round 48). Round 47 asked
    `if "\\r" in content` of what `checkout()` handed back, which is exactly
    what destroys the `\\r`: for the bare-CR shape -- the one `_without_cr`'s
    docstring calls "the one that decides this" -- the guard fired only for
    HEAD, the one version SimpleRCS reconstructs correctly, while 1.0 came
    back as text that was never committed and 1.1 came back as 1.2's text,
    both 200. `diff_versions()` was named as a victim
    by `_without_cr`'s own docstring and guarded by nothing -- measured, it
    reported line 1 changing from `a` to `a\\r` and said nothing about the
    one line that really changed.
    """
    storage.write_page("legacy.md", "a\n", author="a")
    rcs = SimpleRCS(str(storage._history_fs_path("legacy.md")))
    for body in pre_fold_bodies:
        rcs.commit(body, author="a", log="pre-fold")
    rcs.stream.close()

    versions = [entry.version for entry in storage.get_history("legacy.md")]
    assert len(versions) == len(pre_fold_bodies) + 1
    for version in versions:
        with pytest.raises(StorageCorruptionError):
            storage.get_version("legacy.md", version)
    with pytest.raises(StorageCorruptionError):
        storage.diff_versions("legacy.md", versions[-1], versions[0])


def test_a_clean_save_on_a_carriage_return_history_never_serves_wrong_text(storage: LocalFileStorage) -> None:
    """A clean save rewrites HEAD as a delta. Whether that leaves a `\\r` in the
    file, and so the refusal above, is SimpleRCS's affair: a version that is
    served has to be the text that was committed, with its `\\r` folded."""
    storage.write_page("legacy.md", "a\n", author="a")
    rcs = SimpleRCS(str(storage._history_fs_path("legacy.md")))
    for body in ("a\rb\nc\n", "a\rB\nc\n"):
        rcs.commit(body, author="a", log="pre-fold")
    rcs.stream.close()

    storage.write_page("legacy.md", "clean\n", author="a", message="saved after the upgrade")

    # 1.3 is the out-of-band `.md` content the save captured first.
    committed = {"1.0": "a\n", "1.1": "a\nb\nc\n", "1.2": "a\nB\nc\n", "1.3": "a\n", "1.4": "clean\n"}
    for version, text in committed.items():
        try:
            served = storage.get_version("legacy.md", version).content
        except StorageCorruptionError:
            continue
        assert served == text, version


def test_a_carriage_return_in_a_commit_message_does_not_condemn_a_clean_history(
    storage: LocalFileStorage,
) -> None:
    """Guard for the fix above: the refusal is about COMMITTED CONTENT, and
    a `\\r` anywhere in the `.srcs` is not the same question.

    `message` legitimately accepts one (`schemas._has_dangerous_control_
    character()` allows `\\n`/`\\r`/`\\t`) and `rcs.commit(log=...)` stores it
    unfolded, so a scan that just looked for a `\\r` byte would 500 every
    version of a perfectly reconstructible page over its commit message."""
    storage.write_page("m.md", "one\n", author="a", message="first line\r\nsecond line")
    storage.write_page("m.md", "two\n", author="a", message="plain")

    assert storage.get_version("m.md", "1.0").content == "one\n"
    assert storage.get_version("m.md", "1.1").content == "two\n"
    assert "one" in storage.diff_versions("m.md", "1.0", "1.1").diff


def test_unresolved_links_collapses_two_unicode_compositions_of_one_missing_page(
    storage: LocalFileStorage,
) -> None:
    """`check_links` and `/graph` answer the same question about the same
    content, and used to disagree on it.

    `unresolved_links()` deduplicated raw link text, so an NFC-typed and an
    NFD-typed spelling of one missing Korean page -- visually identical, one
    page -- came back as two broken links the author could not tell apart.
    `get_link_graph()` has NFC-normalized this same branch since round 20 and
    `unresolved_assets()` since attachments existed; both fields ship in one
    POST /check-links response.
    """
    nfc = unicodedata.normalize("NFC", "한글노트")
    nfd = unicodedata.normalize("NFD", "한글노트")
    assert nfc != nfd, "test needs two distinct spellings of one name"
    content = f"[[{nfc}]] and [[{nfd}]]\n"
    storage.write_page("Hub.md", content, author="m")

    assert storage.unresolved_links(content, path="Hub.md") == [f"{nfc}.md"]
    assert storage.get_link_graph().unresolved == [f"{nfc}.md"]


def test_no_op_write_reports_the_stored_message_not_the_callers(
    storage: LocalFileStorage,
) -> None:
    """The ABC contract says a content-identical write reports the existing
    version, author, date and message UNCHANGED.

    The author/message fallbacks were shared with the commit branch, where
    falling back to the caller's values is right because `meta` IS that
    commit. On the no-op branch `meta` is the untouched head, so an empty
    stored log -- the default for every write made without a message -- fell
    through to the caller's, and the 200 body described a commit that was
    never made. The two existing guards for this property both seed a
    NON-empty message, which is exactly the half that was already correct.
    """
    storage.write_page("hello.md", "same\n", author="alice")

    again = storage.write_page("hello.md", "same\n", author="bob", message="I definitely changed something")

    assert again.version == "1.0"
    assert again.message == ""
    assert again.author == "alice"
    # The write response and the read that follows it must agree.
    assert storage.read_page("hello.md").message == ""
    assert [(h.version, h.message) for h in storage.get_history("hello.md")] == [("1.0", "")]


def test_search_does_not_answer_a_broken_deployment_with_a_clean_result(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`search()` caught `WikiStorageError`, the base of every storage error,
    so it also swallowed `StorageMisconfiguredError`.

    A deployment that broke AFTER the scan took its path snapshot -- `.srcs`
    replaced by a file, the root unmounted -- was answered with a normal
    result on storage that 500s for every single-page route. That is the
    distinction `PAGE_LEVEL_READ_ERRORS` exists to draw, and
    `alias_index()`, whose skip this method's docstring claims parity with,
    already used it.
    """
    storage.write_page("needle-one.md", "x\n", author="a")
    storage.write_page("needle-two.md", "x\n", author="a")

    real_listing = LocalFileStorage.list_page_paths

    def listing_then_break(self: LocalFileStorage) -> list[str]:
        paths = real_listing(self)
        shutil.rmtree(self.root / self.history_dirname)
        (self.root / self.history_dirname).write_text("not a directory\n")
        return paths

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", listing_then_break)

    with pytest.raises(StorageMisconfiguredError):
        storage.search("needle")


def test_delete_pages_428_does_not_tell_the_client_to_send_if_none_match(
    storage: LocalFileStorage,
) -> None:
    """The 428 body parameterised only the verb, so a DELETE was told it
    could "send If-None-Match to create only".

    `routers/pages.py`'s DELETE declares no such header -- there is no
    create-only concept for a delete -- and storage gates on
    `if_match is None`, so a client that obeyed that half of the message got
    the identical 428 back forever.
    """
    storage.write_page("p.md", "x\n", author="a")

    with pytest.raises(PreconditionRequiredError) as delete_exc:
        storage.delete_page("p.md", author="a", require_precondition=True)
    with pytest.raises(PreconditionRequiredError) as write_exc:
        storage.write_page("p.md", "y\n", author="a", require_precondition=True)

    assert "If-None-Match" not in str(delete_exc.value)
    assert "If-Match" in str(delete_exc.value)
    # The PUT keeps both options: there, create-only is real and the route's
    # own 428 description offers it.
    assert "If-None-Match" in str(write_exc.value)


def test_get_backlinks_charges_its_own_targets_alias_read_to_the_scan_budget(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The target page is skipped by the scan loop (it is a link TARGET, not
    a source), so the lazy alias read of its own frontmatter was the one page
    in the call charged to nobody.

    One request's peak was the whole aggregate budget PLUS the target file,
    whose on-disk size is unbounded -- the same shape round 43 closed for the
    scan loop and round 46 for `_embed_source_for_scan`. It also made the two
    views disagree: with the budget spent, `get_link_graph()` drops the
    aliases and calls the link unresolved while `get_backlinks()` resolved
    it.
    """
    import moziwiki.storage.local as local_module

    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "huge.md").write_text("---\naliases: [Foo]\n---\n" + "x" * 5000)
    (storage.root / "normal.md").write_text("See [[Foo]]\n")

    # Default budget: the alias resolves, and the graph agrees.
    assert storage.get_backlinks("huge.md") == ["normal.md"]

    monkeypatch.setattr(local_module, "_MAX_AGGREGATE_SCAN_BYTES", 1000)  # smaller than huge.md alone

    read_paths: list[str] = []
    real_read_page = LocalFileStorage.read_page

    def spy(self: LocalFileStorage, path: str, *args: object, **kwargs: object):
        read_paths.append(path)
        return real_read_page(self, path, *args, **kwargs)

    monkeypatch.setattr(LocalFileStorage, "read_page", spy)

    with caplog.at_level("ERROR"):
        backlinks = storage.get_backlinks("huge.md")

    assert "huge.md" not in read_paths, "the over-budget target was read whole anyway"
    assert backlinks == []
    assert any("budget" in record.message for record in caplog.records)
    # ...which is exactly what the graph says about the same wiki state.
    assert [(e.source, e.target) for e in storage.get_link_graph().edges] == [("normal.md", "Foo.md")]


@pytest.mark.parametrize("victim", [".srcs", ".obsidian", ".git", "notes/.srcs"])
def test_page_and_asset_listings_survive_a_dot_directory_that_cannot_be_listed(
    tmp_path: Path,
    victim: str,
) -> None:
    """The vault walk descended into directories whose entries it discards
    anyway and re-raised any scandir error there.

    A directory that is writable and traversable but not readable (0300) is a
    mode `_check_dir_is_usable()` accepts, so `/health` is 200 and every
    single-page operation keeps working -- while GET /pages, the sidebar on
    every HTML page, /recent-changes, /graph, backlinks and /check-links all
    500'd, naming a path the listing never wanted. It also falsified
    `list_asset_paths()`'s own documented promise that a broken history tree
    cannot stop the attachment listing (the existing guard for that used a
    dangling `.srcs` symlink, the one flavour of "unusable" the walk happens
    to skip anyway).

    Round 47 pruned exactly `<root>/.srcs`, so the identical failure stayed
    open for every other name the discard rule covers -- `.obsidian`, which
    every Obsidian vault has, `.git`, and a nested `<root>/notes/.srcs`. The
    prune is the walk-side spelling of the discard rule; this parametrization
    is what keeps the two the same rule (round 48).
    """
    root = tmp_path / "wiki"
    storage = LocalFileStorage(root=root)
    storage.write_page("Doc.md", "hello\n", author="a")
    (root / "pic.png").write_bytes(b"png")
    victim_path = root / victim
    if not victim_path.exists():
        victim_path.mkdir(parents=True)
        (victim_path / "junk").write_text("x")

    victim_path.chmod(0o300)  # traversable and writable, not listable
    try:
        assert storage.read_page("Doc.md").content == "hello\n"
        assert storage.list_page_paths() == ["Doc.md"]
        assert storage.list_asset_paths() == ["pic.png"]
        if victim == ".srcs":
            # The one listing that genuinely reads that tree still reports it.
            with pytest.raises(StorageAccessError):
                storage.list_history_paths()
    finally:
        victim_path.chmod(0o700)  # restore for pytest's own tmp_path cleanup


# -- round 47, second pass ---------------------------------------------------


def test_write_page_conflict_error_normalizes_expected_version_through_a_trailing_comma(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed round-47 audit finding:
    _normalized_expected_version() decided "one candidate vs. a list" with
    a bare stripped.split(","), not the module's own
    _split_precondition_parts() -- the function round 37 added because a
    blank segment alongside real content is a FORMATTING artifact, not a
    candidate. So for `If-Match: "9.9",` (a trailing comma, a leading one,
    or an empty repeated header line) _if_match_satisfied() correctly saw
    exactly one entity-tag and 412'd on it, while this display helper fell
    into the "more than one candidate, echo the raw header" branch: the 412
    body reported expected_version '"9.9",' -- quote characters and a stray
    comma -- next to a plain current_version '1.0'. That is the exact
    format mismatch this helper exists to prevent."""
    storage.write_page("a.md", "v1\n", author="alice")  # version 1.0

    with pytest.raises(PageConflictError) as exc_info:
        storage.write_page("a.md", "v2\n", author="alice", if_match='"9.9",')
    assert exc_info.value.expected_version == "9.9"
    assert exc_info.value.current_version == "1.0"


def test_write_page_conflict_error_normalizes_expected_version_through_a_leading_comma(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: a LEADING comma is the same
    formatting artifact and must be normalized the same way."""
    storage.write_page("a.md", "v1\n", author="alice")

    with pytest.raises(PageConflictError) as exc_info:
        storage.write_page("a.md", "v2\n", author="alice", if_match=',"9.9"')
    assert exc_info.value.expected_version == "9.9"


def test_conflict_error_still_echoes_a_genuine_multi_candidate_list_verbatim(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: filtering blank FORMATTING
    segments must not start collapsing a real `1#entity-tag` list -- with
    two genuine candidates there is still no single one to unquote, so the
    raw header stays the honest answer."""
    storage.write_page("a.md", "v1\n", author="alice")

    with pytest.raises(PageConflictError) as exc_info:
        storage.write_page("a.md", "v2\n", author="alice", if_match='"8.8","9.9"')
    assert exc_info.value.expected_version == '"8.8","9.9"'


def test_recreating_a_soft_deleted_page_with_empty_content_is_recorded(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed MEDIUM round-47 audit finding:
    write_page()'s no-op guard compares the caller's content against HEAD,
    and delete_page()'s tombstone commits EMPTY content -- so recreating a
    soft-deleted page with content="" compared equal to HEAD and took the
    no-op branch. Nothing was committed: get_history() still showed
    "[deleted]" at HEAD for a page that now existed, get_recent_changes()
    reported the freshly created page as "[deleted]" at the deleter's
    timestamp, and the 201 body told the creator their new page was
    version 1.1 by the person who deleted it."""
    storage.write_page("foo.md", "real content\n", author="alice")
    storage.delete_page("foo.md", author="bob")

    created = storage.write_page("foo.md", "", author="carol", message="fresh start", if_none_match="*")

    assert created.created is True
    assert created.author == "carol"
    assert created.message == "fresh start"
    history = storage.get_history("foo.md")
    assert [entry.message for entry in history] == ["fresh start", "[deleted]", ""]
    assert created.version == history[0].version
    assert storage.get_recent_changes()[0].message == "fresh start"


@pytest.mark.parametrize("message", ["[deleted]", "[moved to Elsewhere.md]"])
def test_a_commit_message_that_looks_like_a_tombstone_does_not_disable_the_no_op_guard(
    storage: LocalFileStorage,
    message: str,
) -> None:
    """Regression test for a confirmed round-48 audit finding: the guard
    above keyed on the marker log ALONE, and that log field is the caller's
    own `message` (`PageWriteRequest` validates its length and control
    characters, nothing else).

    So a page whose HEAD message happens to be `[deleted]` -- a string an
    agent recording "removed a section" can simply type -- never took the
    no-op branch again: every content-identical PUT committed a fresh
    version whose diff against its parent is empty, unbounded in the number
    of writes. That is the phantom-version pollution of
    `get_recent_changes()` the no-op guard exists to prevent, arriving
    through a user-controlled field. Both tombstones commit EMPTY content,
    so requiring that half costs the recreate case nothing (the two tests
    above pin it) and takes the marker's authority away everywhere else."""
    first = storage.write_page("p.md", "hello\n", author="alice", message=message)

    for _ in range(3):
        again = storage.write_page("p.md", "hello\n", author="alice", message=message)
        assert again.version == first.version

    assert [(h.version, h.message) for h in storage.get_history("p.md")] == [(first.version, message)]


def test_recreating_a_moved_away_page_with_empty_content_is_recorded(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: move_page()'s
    "[moved to ...]" tombstone commits empty content too, so it needs the
    identical treatment -- writing a new, blank page at a name something
    was moved away from must not silently report the move's own signpost
    back as the creation."""
    storage.write_page("Old.md", "content\n", author="alice")
    storage.move_page("Old.md", "New.md", author="alice")

    created = storage.write_page("Old.md", "", author="carol", message="reusing the name")

    assert created.message == "reusing the name"
    assert created.author == "carol"
    assert storage.get_history("Old.md")[0].message == "reusing the name"


def test_rewriting_the_exact_content_of_a_page_whose_file_vanished_is_still_a_no_op(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: the gate is the TOMBSTONE
    marker, not "no live file". A page whose .md was removed out of band
    still has a HEAD that accurately describes its content, so rewriting
    exactly that content really is a no-op and must stay one -- the file
    is restored, no phantom version appears."""
    first = storage.write_page("foo.md", "same\n", author="alice", message="first")
    (storage.root / "foo.md").unlink()

    again = storage.write_page("foo.md", "same\n", author="bob", message="second")

    assert again.version == first.version
    assert again.message == "first"
    assert len(storage.get_history("foo.md")) == 1
    assert storage.read_page("foo.md").content == "same\n"


def test_move_page_removes_the_parent_directory_it_emptied(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed MEDIUM round-47 audit finding:
    round 35 taught delete_page() to remove the now-empty parent directory
    write_page()'s own mkdir(parents=True) created, because leaving it
    behind makes _check_no_directory_collision()'s reverse check reject a
    later flat page at that exact name FOREVER. move_page() empties that
    same directory the same way -- the rename moves the only file out of
    root/foo.md/ -- and never joined the fix."""
    storage.write_page("foo.md/bar.md", "hello nested\n", author="alice")
    assert (storage.root / "foo.md").is_dir()

    storage.move_page("foo.md/bar.md", "bar.md", author="alice")
    assert not (storage.root / "foo.md").exists(), "move_page() left an orphaned empty parent directory"

    # The whole point: the name is usable as a flat page again.
    assert storage.write_page("foo.md", "new flat content\n", author="alice").content == "new flat content\n"


def test_move_page_does_not_remove_a_parent_directory_still_shared_by_a_sibling(
    storage: LocalFileStorage,
) -> None:
    """Regression guard for the fix above: moving one of several sibling
    nested pages must NOT remove their shared parent -- the others still
    live there."""
    storage.write_page("notes/foo.md", "a\n", author="alice")
    storage.write_page("notes/bar.md", "b\n", author="alice")

    storage.move_page("notes/foo.md", "moved.md", author="alice")

    assert (storage.root / "notes").is_dir()
    assert storage.read_page("notes/bar.md").content == "b\n"
    assert storage.read_page("moved.md").content == "a\n"


def test_move_page_rejected_by_if_match_leaves_no_stray_zero_commit_history_file(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed round-47 audit finding: for a page
    with a live .md but no .srcs yet (this module's first-class
    "placed directly on disk" case), SimpleRCS's constructor physically
    creates a header-only, zero-commit .srcs. delete_page()'s own 412
    branch has undone that since round 35; move_page()'s structurally
    identical one never did, so a REJECTED move left the file behind
    permanently -- list_history_paths() reported the path from then on,
    and once the live file was later removed out of band,
    external_changes() read a history yielding no commits and answered
    complete=False: a permanent corruption signal with no corruption."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "Old.md").write_text("placed here by hand\n")

    with pytest.raises(PageConflictError):
        storage.move_page("Old.md", "New.md", author="alice", if_match='"1.0"')

    assert not (storage.root / ".srcs" / "Old.md.srcs").exists(), "rejected move left a stray history file"
    assert storage.list_history_paths() == []

    # The false corruption signal the stray file used to manufacture.
    (storage.root / "Old.md").unlink()
    report = storage.external_changes()
    assert report.unscanned == []
    assert report.complete is True


def test_move_page_survives_a_close_failure_on_its_own_move_tombstone(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression test for a confirmed MEDIUM round-47 audit finding:
    _commit_move_tombstone()'s docstring promises failures are logged and
    swallowed because the move is already durable by then -- but its
    `finally: _close_in_finally(...)` was unguarded, and _close() maps a
    close-time flush failure (ENOSPC/EIO) to StorageAccessError, which
    _close_in_finally re-raises whenever nothing else is propagating, i.e.
    exactly the success path. That exception unwound out of move_page
    itself: a fully completed move reported as a storage failure, with
    _rewrite_backlinks() never running, so every [[link]] to the old name
    stayed red while the caller believed nothing had happened."""
    storage.write_page("Old.md", "content\n", author="alice")
    storage.write_page("linker.md", "see [[Old]]\n", author="alice")

    real_close = LocalFileStorage._close
    failed_once = False

    def close_then_fail(rcs, rel_path):
        nonlocal failed_once
        real_close(rcs, rel_path)
        # The first close after the renames is the move tombstone's own.
        if not failed_once and (storage.root / "New.md").exists():
            failed_once = True
            raise StorageAccessError(rel_path)

    monkeypatch.setattr(LocalFileStorage, "_close", staticmethod(close_then_fail))

    with caplog.at_level(logging.ERROR):
        result = storage.move_page("Old.md", "New.md", author="alice", rewrite_links=True)

    assert failed_once, "the close failure never fired -- the test is not exercising the fix"
    assert result.rewritten == ["linker.md"]
    assert "failed to close the move-tombstone history file" in caplog.text
    monkeypatch.undo()
    assert storage.read_page("linker.md").content == "see [[New]]\n"


def test_directory_collision_os_error_is_logged_against_the_caller_that_hit_it(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression test for a confirmed round-47 audit finding:
    _check_no_directory_collision() is shared by write_page(), move_page()
    and _reconcile_one(), but its OSError handler hardcoded the label
    "write_page:" -- so a permission/OS failure during a move or a
    reconcile sweep was recorded as a write_page failure on a path nobody
    PUT. The client-facing message deliberately omits str(exc), so the log
    is the only diagnostic these paths have."""
    storage.write_page("Old.md", "content\n", author="alice")

    real_mode = local_storage._mode

    def flaky_mode(path: Path, **kwargs: bool) -> int:
        if path.name == "New.md":
            raise PermissionError(13, "simulated permission denied")
        return real_mode(path, **kwargs)

    monkeypatch.setattr(local_storage, "_mode", flaky_mode)
    with caplog.at_level(logging.ERROR), pytest.raises(StorageAccessError):
        storage.move_page("Old.md", "New.md", author="alice")

    assert "move_page: permission/OS error checking for a directory collision" in caplog.text
    assert "write_page:" not in caplog.text


def test_diff_versions_hunk_header_after_an_exotic_line_break_still_gets_its_newline(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed MEDIUM round-47 audit finding:
    _HUNK_HEADER_WITHOUT_NEWLINE_RE anchored with `^` + re.MULTILINE,
    which matches only after "\\n" -- while SimpleRCS.diff() splits its
    line list with str.splitlines(keepends=True), which ALSO breaks on
    U+2028, U+0085, \\v, \\f and \\x1c-\\x1e. A hunk whose last line ends
    with one of those is followed by a genuine difflib hunk header the
    anchor could not see, so round 34's fix silently skipped it and that
    hunk's first body line was swallowed into the gray hunk-header row
    again. The comment above the pattern claimed this had "zero
    false-negative cost".

    Driven entirely through the out-of-band capture path -- a file dropped
    in the vault, then reconcile() -- because that is how such a codepoint
    actually reaches history: schemas._has_dangerous_control_character()
    rejects it in a `content` field, but the capture reads the live file
    verbatim and commits it."""
    # The U+2028 sits exactly 3 lines (difflib's context window) after the
    # first change, so hunk 1's last emitted line is the one ending in it.
    original = "a\nb\nc\nd\u2028e\nf\ng\nh\ni\nj\nk\nl\n"
    changed = original.replace("a\n", "A\n", 1).replace("l\n", "L\n", 1)
    storage.root.mkdir(parents=True, exist_ok=True)
    page_path = storage.root / "p.md"
    page_path.write_text(original, encoding="utf-8", newline="")
    storage.reconcile()
    page_path.write_text(changed, encoding="utf-8", newline="")
    storage.reconcile()

    diff = storage.diff_versions("p.md", "1.0", "1.1").diff

    hunk_headers = [line for line in diff.splitlines() if line.startswith("@@")]
    assert len(hunk_headers) == 2
    for header in hunk_headers:
        # Its own complete line, with nothing of the body glued onto it.
        assert header.endswith("@@"), f"hunk header swallowed its first body line: {header!r}"
        assert header + "\n" in diff


def test_head_meta_reports_corrupted_history_as_corruption_not_a_generic_value_error(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression test for a confirmed round-47 audit finding: _head_meta()
    ordered `except ValueError` (round 23) ABOVE
    `except SimpleRCSCorruptionError`, and SimpleRCSCorruptionError
    subclasses ValueError -- so the corruption clause could never run. Its
    warning was unreachable and every corrupted-history case was logged as
    a generic "raised ValueError opening", leaving an operator grepping for
    the corruption message with nothing. Every sibling method
    (get_history/get_version/diff_versions) already had the order right."""
    from simple_rcs.simple_rcs import SimpleRCSCorruptionError

    storage.write_page("p.md", "content\n", author="alice")

    def corrupted_log(*args, **kwargs):
        raise SimpleRCSCorruptionError("simulated corrupted history")

    monkeypatch.setattr(SimpleRCS, "log", corrupted_log)
    with caplog.at_level(logging.WARNING):
        page = storage.read_page("p.md")

    # Still degrades rather than blocking the read -- unchanged.
    assert page.content == "content\n"
    assert "reported corrupted history" in caplog.text
    assert "raised ValueError opening" not in caplog.text


# -- composition twins: refused where they are CREATED (round 47) -----------
#
# READ THIS BEFORE ADDING OR "SIMPLIFYING" A TEST HERE.
#
# macOS/APFS -- the machine this project is developed on -- FOLDS Unicode
# composition: write the Jamo-decomposed spelling of "회의.md" and the
# precomposed spelling is the same file. ext4, the deployment target, does
# not. So the state these tests guard against CANNOT EXIST on the dev box,
# and the obvious test is a trap:
#
#     storage.write_page(NFD, ...); with pytest.raises(...): write_page(NFC, ...)
#
# is green on macOS WITH the fix and green on macOS WITHOUT it, because the
# second call is an ordinary update either way. It only ever goes red on
# Linux. A test whose premise is impossible on the machine it runs on is a
# guard that does not guard -- which is the category round 47 spent most of
# its time on -- so the coverage here is deliberately in two halves:
#
#   (a) FILESYSTEM-INDEPENDENT, runs everywhere, and is the half that
#       actually protects the dev box. `_check_no_composition_twin()`'s only
#       filesystem input is the module-level `_directory_entry_names()`
#       seam, so these substitute a LISTING containing both spellings and
#       drive the REAL `write_page`/`move_page` -- real locks, real gate
#       ordering, real exception, real HTTP status. Same technique, and the
#       same reason, as `_ambiguous_targets_over()` further up this file.
#       Delete either call site and these fail on macOS.
#
#   (b) REAL FILESYSTEM, skipped when the filesystem folds -- gated on a
#       measured probe of `tmp_path`, never on `sys.platform` (a Linux dev
#       box, or a folding network mount under a Linux CI runner, each need
#       the answer that matches the actual filesystem). These are the only
#       tests that can cover the self-rename, which on macOS is refused by
#       `DestinationExistsError` before the new gate is ever reached -- fix
#       or no fix. Run them with:
#
#           docker run --rm -v "$PWD":/w -w /w moziwiki sh -c \
#             'pip install -q --target /tmp/tp pytest;
#              PYTHONPATH=/w/src/moziwiki:/tmp/tp /app/.venv/bin/python -m pytest tests/ -q -rs'
#
#       pytest is installed on the side because `Dockerfile`'s `uv sync
#       --frozen --no-dev` deliberately leaves it out of the runtime image,
#       and a plain `python:3.13-slim` has none of this project's deps.
#       The `-rs` is not optional either: CI runs on ext4 only, and a skip
#       nobody prints is a skip nobody ever notices.

_TWIN_NFC = unicodedata.normalize("NFC", "회의.md")
_TWIN_NFD = unicodedata.normalize("NFD", "회의.md")
assert _TWIN_NFC != _TWIN_NFD, "these two spellings are the entire premise of this section"


def _substitute_directory_listing(
    monkeypatch: pytest.MonkeyPatch,
    injected: dict[Path, list[str]] | None = None,
):
    """Replaces the `_directory_entry_names()` seam with a RECORDING double
    that appends `injected[directory]` to the real listing.

    Returns the list of directories the double was asked about. Recording,
    not a bare stub, on purpose: half the assertions below are that the
    directory is NEVER read (an update, an ASCII create), and a stub cannot
    tell "correctly skipped" from "silently stopped being called because
    somebody reimplemented the check as two `lstat` probes"."""
    injected = injected or {}
    real = local_storage._directory_entry_names
    asked: list[Path] = []

    def recording(directory: Path) -> list[str]:
        asked.append(Path(directory))
        extra = injected.get(Path(directory))
        try:
            names = real(directory)
        except FileNotFoundError:
            if extra is None:
                raise
            names = []
        return names + list(extra or [])

    monkeypatch.setattr(local_storage, "_directory_entry_names", recording)
    return asked


def test_write_page_refuses_to_create_a_second_composition_of_one_name(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported bug, made testable on a filesystem that cannot host it.

    On ext4 `write_page(NFD)` followed by `write_page(NFC)` produced two
    files with one visible name -- indistinguishable in a listing, and one
    `[[회의]]` key between them, so no spelling addresses either. The NFD
    twin is supplied through the listing seam rather than written, because
    writing it would make the second call an ordinary update here."""
    storage.write_page("seed.md", "s\n", author="alice")  # so the root exists
    asked = _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_NFD]})

    with pytest.raises(CompositionTwinError) as excinfo:
        storage.write_page(_TWIN_NFC, "meeting\n", author="alice")

    assert asked == [storage.root], "the check must actually read the destination's own directory"
    assert excinfo.value.existing == _TWIN_NFD
    assert "looks identical" in str(excinfo.value)


def test_a_refused_composition_twin_leaves_no_page_and_no_phantom_history(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal has to land BEFORE `SimpleRCS(...)` is constructed, which
    creates the `.srcs` file merely by opening it. A gate placed after that
    would 409 the client while leaving a real, permanently-readable history
    at a path `GET` still 404s on -- the exact failure round 33's and round
    40's collision gates were positioned to avoid, and every naive client
    retry appends another commit to it."""
    storage.write_page("seed.md", "s\n", author="alice")
    _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_NFD]})

    with pytest.raises(CompositionTwinError):
        storage.write_page(_TWIN_NFC, "meeting\n", author="alice")

    assert storage.list_page_paths() == ["seed.md"]
    assert storage.list_history_paths() == ["seed.md"], "no .srcs was seeded for the refused path"


def test_move_page_refuses_a_destination_that_already_has_a_composition_twin(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second half of the same bug: the destination gates around this one
    are byte-exact on `dest`, so `move_page("Draft.md", NFC)` sailed past them
    while an NFD twin sat in the same directory."""
    storage.write_page("Draft.md", "d\n", author="alice")
    before = storage.read_page("Draft.md").version
    asked = _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_NFD]})

    with pytest.raises(CompositionTwinError) as excinfo:
        storage.move_page("Draft.md", _TWIN_NFC, author="alice")

    assert asked == [storage.root]
    assert "Cannot move to" in str(excinfo.value), "the message's verb follows the operation, not the caller label"
    assert storage.read_page("Draft.md").version == before, "a refused move must not disturb its source"


def test_updating_an_existing_page_never_scans_its_directory(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """This is what keeps a vault that ALREADY holds twins writable -- from
    Obsidian on a Mac, a Dropbox/JuiceFS sync, or from before this gate
    existed. The check hangs off `page_exists_live`, so every write to a page
    that is already there is an update and never reaches it. It is also why
    the read-then-write hot path pays nothing."""
    storage.write_page(_TWIN_NFC, "first\n", author="alice")
    asked = _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_NFD]})

    storage.write_page(_TWIN_NFC, "second\n", author="alice", if_match="1.0")

    assert asked == [], "an update must not scan, twin in the listing or not"
    assert storage.read_page(_TWIN_NFC).content == "second\n"


def test_creating_a_plain_ascii_page_never_scans_its_directory(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fast path, asserted as a syscall-count property rather than as a
    timing claim: a pure-ASCII name (bar the three characters below) has no
    canonical equivalent, so there is nothing a listing could tell it."""
    asked = _substitute_directory_listing(monkeypatch)

    storage.write_page("notes/meeting-2026.md", "a\n", author="alice")

    assert asked == []


def test_creating_an_ascii_page_whose_name_does_have_a_non_ascii_twin_scans(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`name.isascii()` alone is NOT a sound fast path, which is the whole
    reason `_ASCII_WITH_A_NON_ASCII_TWIN` exists. U+212A KELVIN SIGN
    canonically normalizes to a plain ASCII 'K', so `K.md` really can have a
    twin -- and an `isascii()`-only gate would skip the scan and create it."""
    kelvin = "K.md"
    assert unicodedata.normalize("NFC", kelvin) == "K.md"
    storage.write_page("seed.md", "s\n", author="alice")
    asked = _substitute_directory_listing(monkeypatch, {storage.root: [kelvin]})

    with pytest.raises(CompositionTwinError):
        storage.write_page("K.md", "kelvin\n", author="alice")

    assert asked == [storage.root]


def test_the_ascii_fast_path_constant_is_exactly_what_unicodedata_says_it_is() -> None:
    """Pins `_ASCII_WITH_A_NON_ASCII_TWIN` to its derivation instead of
    leaving three magic characters in the module.

    Derived rather than asserted literally: a Unicode data bump that adds a
    fourth ASCII-targeting singleton decomposition would silently open a hole
    in the fast path, and this is what turns that into a red suite. Cheap
    enough to run every time (~0.08s) because it filters on
    `decomposition()` before normalizing."""
    derived = set()
    for codepoint in range(0x80, 0x110000):
        char = chr(codepoint)
        if not unicodedata.decomposition(char):
            continue
        decomposed = unicodedata.normalize("NFD", char)
        if decomposed.isascii():
            derived.update(decomposed)

    assert derived == set(_ASCII_WITH_A_NON_ASCII_TWIN), (
        "an ASCII character reachable by canonical normalization from a non-ASCII one "
        "has a twin the fast path must not skip"
    )


def test_the_check_excuses_only_the_source_it_was_told_to_excuse(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`allow=` is load-bearing, and it is a full rel path rather than a bare
    basename. Four cases, because three of them are ways to get this wrong:
    forgetting the parameter breaks the canonicalizing self-rename, treating
    it as a blanket opt-out lets any move through, and comparing basenames
    lets `A/회의(NFD).md -> B/회의(NFC).md` create a real twin in `B`.

    Called directly because the self-rename cannot be driven end-to-end on a
    folding filesystem -- `move_page(NFD, NFC)` is refused there by
    `_safe_exists(dest_page)` with `DestinationExistsError`, before this gate
    is reached, both before and after this fix."""
    storage.write_page("seed.md", "s\n", author="alice")
    _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_NFD], storage.root / "B": [_TWIN_NFD]})
    dest_page = storage.root / _TWIN_NFC

    def check(allow):
        storage._check_no_composition_twin(_TWIN_NFC, dest_page, caller="move_page", allow=allow)

    with pytest.raises(CompositionTwinError):
        check(None)
    check(_TWIN_NFD)  # the self-rename: the only entry that matches IS the source
    with pytest.raises(CompositionTwinError):
        check("seed.md")
    with pytest.raises(CompositionTwinError):
        storage._check_no_composition_twin(
            "B/" + _TWIN_NFC, storage.root / "B" / _TWIN_NFC, caller="move_page", allow="A/" + _TWIN_NFD
        )


def test_each_call_site_passes_its_own_operation_and_exclusion(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The exclusion above is only load-bearing if `move_page` actually
    passes it -- and the message's verb is only right if the operation is
    passed too. Delete `allow=source` and the self-rename starts 409ing on
    ext4, which no macOS test can otherwise see."""
    calls: list[tuple[str, str, str, str | None]] = []
    real = LocalFileStorage._check_no_composition_twin

    def recording(self, rel_path, page_path, *, caller, operation="create", allow=None):
        calls.append((caller, rel_path, operation, allow))
        return real(self, rel_path, page_path, caller=caller, operation=operation, allow=allow)

    monkeypatch.setattr(LocalFileStorage, "_check_no_composition_twin", recording)

    storage.write_page(_TWIN_NFC, "a\n", author="alice")
    storage.move_page(_TWIN_NFC, "b/" + _TWIN_NFD, author="alice")

    assert calls == [
        ("write_page", _TWIN_NFC, "create", None),
        ("move_page", "b/" + _TWIN_NFD, "move", _TWIN_NFC),
    ]


def test_a_directory_that_cannot_be_listed_is_a_mapped_500_not_a_crash(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Same handling as `_check_no_directory_collision()`'s: a permission
    failure is a `StorageAccessError` whose message withholds the OS text
    (it carries an absolute server path), which makes the log line the only
    diagnostic -- so `caller` has to be in it."""

    def denied(directory: Path) -> list[str]:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(local_storage, "_directory_entry_names", denied)

    with caplog.at_level(logging.ERROR), pytest.raises(StorageAccessError) as excinfo:
        storage.write_page(_TWIN_NFC, "a\n", author="alice")

    assert "Permission denied" not in str(excinfo.value)
    assert "write_page" in caplog.text
    assert "composition twin" in caplog.text


def test_a_destination_directory_that_does_not_exist_yet_holds_nothing_to_collide_with(
    storage: LocalFileStorage,
) -> None:
    """A nested create is the common case where the parent is not there yet,
    and `_directory_entry_names()` raises `FileNotFoundError` for it. That
    has to mean "empty", not 500."""
    page = storage.write_page("brand/new/" + _TWIN_NFC, "a\n", author="alice")

    assert page.path == "brand/new/" + _TWIN_NFC


# -- the same thing again, against a filesystem that really preserves both --


@pytest.fixture
def composition_preserving_fs(tmp_path: Path) -> None:
    """Skips unless THIS filesystem stores both compositions separately.

    A measured probe, not `sys.platform`: what matters is the behaviour of
    the filesystem the suite is actually running on. Same shape as
    `tests/test_vault_snapshot.py`'s `shutil.which("git")` skip."""
    probe = tmp_path / "probe"
    probe.mkdir()
    (probe / _TWIN_NFD).write_text("x")
    if (probe / _TWIN_NFC).exists():
        pytest.skip(
            "this filesystem FOLDS Unicode composition (macOS/APFS does), so a "
            "composition twin cannot be created on it at all -- the state this "
            "test guards against is unreachable here. Run it on ext4 -- see this "
            "section's own header comment for the container one-liner."
        )


def test_two_compositions_of_one_name_cannot_both_be_created(
    storage: LocalFileStorage, composition_preserving_fs: None
) -> None:
    """The bug end to end, with two files that really would coexist. This is
    the assertion the seam-substituted test above stands in for on a folding
    filesystem -- and the one that was measured failing before the fix, with
    `list_page_paths()` returning two identical-looking names."""
    storage.write_page(_TWIN_NFD, "first\n", author="alice")

    with pytest.raises(CompositionTwinError):
        storage.write_page(_TWIN_NFC, "second\n", author="alice")

    assert storage.list_page_paths() == [_TWIN_NFD]


def test_a_page_can_still_be_renamed_from_one_composition_to_the_other(
    storage: LocalFileStorage, composition_preserving_fs: None
) -> None:
    """Canonicalizing ONE page's name is a rename, not a twin, and it is how
    someone cleans up after an IME that produced the other form. It cannot be
    tested anywhere else: on a folding filesystem `move_page(NFD, NFC)` is
    refused by `DestinationExistsError` today, fix or no fix, so the dev box
    can observe neither the bug nor the fix here."""
    storage.write_page(_TWIN_NFD, "meeting\n", author="alice")

    storage.move_page(_TWIN_NFD, _TWIN_NFC, author="alice")

    assert storage.list_page_paths() == [_TWIN_NFC]
    assert storage.read_page(_TWIN_NFC).content == "meeting\n"


def test_a_vault_that_already_holds_composition_twins_stays_writable(
    storage: LocalFileStorage, composition_preserving_fs: None
) -> None:
    """Constraint the fix must not break: twins arrive out of band (Obsidian
    on a Mac, a Dropbox/JuiceFS sync, `git checkout`) and this module treats
    that as first class. Both stay writable, both stay deletable, `reconcile()`
    sweeps them, and either can be renamed away -- which is the cleanup path.

    Placed on disk behind the API's back deliberately, because that is the
    only way the state arises now."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / _TWIN_NFD).write_text("a\n")
    (storage.root / _TWIN_NFC).write_text("b\n")

    assert storage.write_page(_TWIN_NFD, "a2\n", author="alice", if_match="").version == "1.1"
    assert storage.write_page(_TWIN_NFC, "b2\n", author="alice", if_match="").version == "1.1"
    assert storage.reconcile().failed == []
    storage.delete_page(_TWIN_NFC, author="alice", if_match="1.1")
    storage.move_page(_TWIN_NFD, "meeting.md", author="alice")

    assert storage.list_page_paths() == ["meeting.md"]


# -- round 47, second pass: what the first pass left unguarded ---------------
#
# The leaf-level check above survived nine mutations. These close what three
# adversarial reviewers found around it: a gate placement nothing pinned, the
# DIRECTORY half of the same bug, a deliberate decision that was made by
# accident, and a log line that is the only diagnostic and had no test.

_TWIN_DIR_NFC = unicodedata.normalize("NFC", "노트")
_TWIN_DIR_NFD = unicodedata.normalize("NFD", "노트")
assert _TWIN_DIR_NFC != _TWIN_DIR_NFD, "these two spellings are the entire premise of the directory tests below"


def test_a_refused_move_to_a_composition_twin_seeds_no_history_at_the_source(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`move_page`'s gate PLACEMENT, pinned the way `write_page`'s already is
    by `test_a_refused_composition_twin_leaves_no_page_and_no_phantom_history`
    -- found auditing this in round 47's second pass. The check sits before
    `SimpleRCS(str(source_hist))` is constructed and, until this test, nothing
    made it stay there: moving the call below that line passed the ENTIRE
    suite (measured, 1666 passed) while leaving a permanent zero-commit
    `.srcs` at the SOURCE of every refused move -- `list_history_paths()` went
    from `[]` to `['Draft.md']`.

    The source has to be a page with a live `.md` and NO history yet -- the
    "placed directly on disk / Dropbox-JuiceFS sync" page this module treats
    as first class -- because that is the only shape where SimpleRCS's
    constructor CREATES the file rather than opening an existing one, and so
    the only shape where the debris is visible at all. That debris is not
    cosmetic: `list_history_paths()` reports the path from then on, and once
    the live file later goes away out of band, `external_changes()` reads a
    history that yields no commits and returns `complete=False` -- the shape
    its own comment calls "what a corrupted `.srcs` looks like from here"."""
    storage.root.mkdir(parents=True, exist_ok=True)
    (storage.root / "Draft.md").write_text("d\n", encoding="utf-8")
    _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_NFD]})

    with pytest.raises(CompositionTwinError):
        storage.move_page("Draft.md", _TWIN_NFC, author="alice")

    assert storage.list_history_paths() == [], "a refused move must not seed a history at the source it refused to move"
    assert storage.list_page_paths() == ["Draft.md"]


def test_write_page_refuses_to_create_a_second_composition_of_a_directory_name(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reported bug's DIRECTORY half, which the leaf gate cannot see
    because each leaf is alone in its own parent. Measured in this project's
    container before the fix: `write_page("노트(NFD)/a.md")` then
    `write_page("노트(NFC)/b.md")` -- two ordinary PUTs on the public API --
    left `list_page_paths()` reporting `['노트/a.md', '노트/b.md']`.

    The twin directory is supplied through the listing seam rather than
    created, for the reason this section's header gives: on macOS creating it
    for real would fold onto the first one and the second write would be an
    ordinary create into the SAME directory."""
    storage.write_page("seed.md", "s\n", author="alice")  # so the root exists
    asked = _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_DIR_NFD]})

    with pytest.raises(CompositionTwinError) as excinfo:
        storage.write_page(_TWIN_DIR_NFC + "/b.md", "b\n", author="alice")

    assert asked == [storage.root], "the check must read the parent of the DIRECTORY it would create"
    assert excinfo.value.segment == _TWIN_DIR_NFC, "the message has to name the segment, not the leaf"
    assert excinfo.value.existing == _TWIN_DIR_NFD
    assert "path segment" in str(excinfo.value)
    assert "b.md" not in str(excinfo.value).split(":", 1)[1], (
        "the leaf is fine; blaming it sends the caller to rename the wrong thing"
    )


def test_a_refused_directory_composition_twin_leaves_nothing_behind(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same placement argument as the leaf gate's, one level up: the refusal
    lands before any `mkdir`, before `SimpleRCS(...)`, and therefore before
    the `.srcs` tree's mirrored directory exists either. A gate placed after
    `page_path.parent.mkdir(parents=True)` would 409 the client while leaving
    the empty twin folder on disk permanently -- and the NEXT write into it
    would then find an existing directory, skip this check, and create the
    very pair it just refused."""
    storage.write_page("seed.md", "s\n", author="alice")
    _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_DIR_NFD]})

    with pytest.raises(CompositionTwinError):
        storage.write_page(_TWIN_DIR_NFC + "/b.md", "b\n", author="alice")

    assert storage.list_page_paths() == ["seed.md"]
    assert storage.list_history_paths() == ["seed.md"]
    assert not (storage.root / _TWIN_DIR_NFC).exists(), "no live directory was created for the refused path"
    assert not (storage.root / ".srcs" / _TWIN_DIR_NFC).exists(), "and none in the mirrored history tree either"


def test_writing_into_a_directory_that_already_has_a_twin_stays_allowed(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The constraint the directory gate must not break, and the reason it
    hangs off directory CREATION rather than scanning every ancestor of every
    write. Twins arrive out of band -- Obsidian on a Mac, a Dropbox/JuiceFS
    sync, `git checkout` -- and this module treats an already-twinned vault as
    fully writable. Scanning every ancestor would 409 every write into a
    folder that is already twinned, i.e. lock the vault instead of cleaning
    it up.

    The syscall assertion is the actual guard: an existing ancestor must never
    even be looked at. The Korean leaf is included so the one listing that IS
    read is provably the leaf gate's, not a re-litigation of the folder."""
    storage.write_page(_TWIN_DIR_NFD + "/a.md", "a\n", author="alice")
    asked = _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_DIR_NFC]})

    storage.write_page(_TWIN_DIR_NFD + "/b.md", "b\n", author="alice")
    storage.write_page(_TWIN_DIR_NFD + "/" + _TWIN_NFC, "k\n", author="alice")

    assert asked == [storage.root / _TWIN_DIR_NFD], (
        "only the Korean LEAF's own parent may be scanned -- the twin in the ROOT's listing "
        "belongs to a directory that already exists, and re-litigating it makes an "
        "already-twinned vault unwritable"
    )
    assert sorted(storage.list_page_paths()) == sorted(
        [_TWIN_DIR_NFD + "/a.md", _TWIN_DIR_NFD + "/b.md", _TWIN_DIR_NFD + "/" + _TWIN_NFC]
    )


def test_only_the_first_ancestor_that_does_not_exist_is_ever_scanned(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cost, asserted as a syscall count rather than a timing claim: at most
    ONE extra `scandir` per create, however deep the new path is. Every
    ancestor below the first missing one has a parent that does not exist, so
    its listing is empty by construction and reading it would be a syscall
    that can never return anything. Drop the `return` that ends the walk and
    this goes red with a second entry."""
    asked = _substitute_directory_listing(monkeypatch)

    page = storage.write_page(_TWIN_DIR_NFC + "/" + _TWIN_DIR_NFD + "/x.md", "a\n", author="alice")

    assert page.path == _TWIN_DIR_NFC + "/" + _TWIN_DIR_NFD + "/x.md"
    assert asked == [storage.root], "the outermost missing ancestor's parent, and nothing deeper"


def test_a_new_directory_whose_name_is_plain_ascii_never_scans(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same fast path the leaf gate has, on segments -- and it is the same
    code (`_sibling_names_for_composition_check()`), so the same
    `_ASCII_WITH_A_NON_ASCII_TWIN` correction applies to directory names too.
    A pure-ASCII segment has no canonical equivalent, so a listing could tell
    it nothing."""
    asked = _substitute_directory_listing(monkeypatch)

    storage.write_page("notes/2026/meeting.md", "a\n", author="alice")

    assert asked == []


def test_the_directory_gate_reports_the_segment_and_the_verb_of_its_caller(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`move_page` passes `operation="move"` to the directory gate as well as
    to the leaf one. Forgetting it produces "Cannot create ..." on a
    `POST .../move`, which sends the caller looking at the wrong request.

    Deliberately NO `allow=` on this gate, unlike the leaf one: the entry it
    would excuse is the SOURCE's own directory, and moving a page out of
    `노트(NFD)/` into a new `노트(NFC)/` is exactly the folder-canonicalizing
    workflow this gate refuses on purpose (see its docstring's THE TRADE THIS
    TAKES, and `test_canonicalizing_a_folder_one_page_at_a_time_is_the_trade_this_takes`
    below, which is the version that really moves a page OUT of the twin).

    The source here sits outside the twin folder, and it has to: with the NFD
    directory really on disk, a folding filesystem answers `exists()` for the
    NFC spelling too, so the gate is skipped and the move is an ordinary
    in-place rename. That case is only reachable on ext4, which is why the
    real-filesystem test carries it and this one carries the message."""
    storage.write_page("Draft.md", "d\n", author="alice")
    _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_DIR_NFD]})

    with pytest.raises(CompositionTwinError) as excinfo:
        storage.move_page("Draft.md", _TWIN_DIR_NFC + "/a.md", author="alice")

    assert str(excinfo.value).startswith("Cannot move to")
    assert excinfo.value.segment == _TWIN_DIR_NFC
    assert storage.read_page("Draft.md").content == "d\n", "a refused move must not disturb its source"


def test_the_refusal_log_line_escapes_the_name_it_reports(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The WARNING is not decoration -- it is the ONLY place the two spellings
    can be told apart at all. The 409 body deliberately withholds the
    offending sibling (it renders pixel-identically to what the caller sent,
    so printing it reads as "'회의.md' collides with '회의.md'"), which puts the
    whole diagnostic burden on this line. Logged RAW, the log says the same
    unhelpful thing; `unicode_escape` is what makes `\\u1112\\u116c...` legible
    beside the caller's `\\ud68c\\uc758...`.

    Both gates, because they log separately and only one of them was written
    first."""
    storage.write_page("seed.md", "s\n", author="alice")
    _substitute_directory_listing(monkeypatch, {storage.root: [_TWIN_NFD, _TWIN_DIR_NFD]})

    with caplog.at_level(logging.WARNING):
        with pytest.raises(CompositionTwinError):
            storage.write_page(_TWIN_NFC, "a\n", author="alice")
        leaf_log = caplog.text
        caplog.clear()
        with pytest.raises(CompositionTwinError):
            storage.write_page(_TWIN_DIR_NFC + "/b.md", "b\n", author="alice")
        directory_log = caplog.text

    # `repr()` because the format string uses `%r` on an ALREADY-escaped
    # ASCII string, which doubles each backslash -- `'\\u1112...'` on the
    # line. Left as `%r` rather than `%s`: `unicode_escape` does not escape
    # spaces, so the quotes are what make a trailing-space name visible.
    escaped_leaf = repr(_TWIN_NFD.encode("unicode_escape").decode("ascii"))
    assert escaped_leaf in leaf_log, "the sibling's spelling has to be readable, not just present"
    assert _TWIN_NFD not in leaf_log, "raw, it is indistinguishable from the name the caller sent"
    assert "write_page" in leaf_log, "`caller` is the only thing saying which method refused"

    escaped_dir = repr(_TWIN_DIR_NFD.encode("unicode_escape").decode("ascii"))
    assert escaped_dir in directory_log
    assert repr(_TWIN_DIR_NFC.encode("unicode_escape").decode("ascii")) in directory_log, (
        "the segment the caller ASKED for, escaped too -- one escaped name beside one raw one "
        "is still two lines a reader cannot compare"
    )
    assert _TWIN_DIR_NFD not in directory_log
    assert "write_page" in directory_log


def test_a_directory_this_process_cannot_list_fails_the_create_closed(
    storage: LocalFileStorage, caplog: pytest.LogCaptureFixture
) -> None:
    """A DELIBERATE decision, recorded here because it changed behaviour and
    the other choice is defensible on its face -- found auditing this in round
    47's second pass. Mode 0o333 (writable and executable, NOT readable) is a
    real if unusual directory. Before the composition gate existed, creating a
    page in one succeeded; now a non-ASCII name 500s there, and
    asymmetrically, since an ASCII name in the same directory still succeeds.

    Failing closed was chosen over treating "cannot list" as "nothing to
    collide with", on the measurement in the third assertion rather than on
    taste: a vault holding a directory this process cannot list ALREADY
    answers `GET /pages` -- and `/graph`, `/ambiguous-targets`, backlinks,
    every wiki-wide sweep -- with this exact `StorageAccessError`. So the
    "prior behaviour" being preserved is a successful write into a vault that
    cannot be listed at all, creating a page nothing in this app can
    enumerate. Reporting the misconfiguration at the write is better than
    silently creating, blind, the one state this gate exists to prevent.

    The asymmetry is not sloppiness: for an ASCII name a listing provably has
    nothing to say (`_ASCII_WITH_A_NON_ASCII_TWIN`), so there is no question
    being answered blind. This is data hygiene, not a security boundary --
    nothing is destroyed either way, and an out-of-band writer can still make
    the pair."""
    locked = storage.root / "locked"
    locked.mkdir(parents=True)
    locked.chmod(0o333)  # writable and traversable, not listable
    try:
        with caplog.at_level(logging.ERROR), pytest.raises(StorageAccessError) as excinfo:
            storage.write_page("locked/" + _TWIN_NFC, "a\n", author="alice")
        assert "Permission denied" not in str(excinfo.value), "the OS text carries an absolute server path"
        assert "write_page" in caplog.text and "composition twin" in caplog.text

        assert storage.write_page("locked/ascii.md", "a\n", author="alice").path == "locked/ascii.md"

        with pytest.raises(StorageAccessError):
            storage.list_page_paths()
    finally:
        locked.chmod(0o755)  # restore for pytest's own tmp_path cleanup


# -- directory twins, against a filesystem that really preserves both -------


def test_two_compositions_of_one_directory_name_cannot_both_be_created(
    storage: LocalFileStorage, composition_preserving_fs: None
) -> None:
    """The measured bug, end to end, with two folders that really would
    coexist. This is the assertion the seam-substituted tests above stand in
    for on a folding filesystem, and the exact sequence reported: two ordinary
    PUTs, no move, no out-of-band writing."""
    storage.write_page(_TWIN_DIR_NFD + "/a.md", "a\n", author="alice")

    with pytest.raises(CompositionTwinError):
        storage.write_page(_TWIN_DIR_NFC + "/b.md", "b\n", author="alice")

    assert storage.list_page_paths() == [_TWIN_DIR_NFD + "/a.md"]


def test_a_vault_that_already_holds_twinned_directories_stays_writable(
    storage: LocalFileStorage, composition_preserving_fs: None
) -> None:
    """Constraint 2 on real twins rather than injected ones. Placed on disk
    behind the API's back deliberately, because that is the only way the state
    arises now -- and both folders have to keep taking new pages, including
    Korean-named ones, or the fix has traded one unusable state for another."""
    (storage.root / _TWIN_DIR_NFD).mkdir(parents=True)
    (storage.root / _TWIN_DIR_NFC).mkdir(parents=True)

    assert storage.write_page(_TWIN_DIR_NFD + "/x.md", "x\n", author="alice").path == _TWIN_DIR_NFD + "/x.md"
    assert storage.write_page(_TWIN_DIR_NFC + "/y.md", "y\n", author="alice").path == _TWIN_DIR_NFC + "/y.md"
    korean = _TWIN_DIR_NFD + "/" + _TWIN_NFC
    assert storage.write_page(korean, "k\n", author="alice").path == korean
    assert storage.move_page(_TWIN_DIR_NFD + "/x.md", _TWIN_DIR_NFD + "/z.md", author="alice").path == (
        _TWIN_DIR_NFD + "/z.md"
    )


def test_canonicalizing_a_folder_one_page_at_a_time_is_the_trade_this_takes(
    storage: LocalFileStorage, composition_preserving_fs: None
) -> None:
    """The cost of the directory gate, pinned so it is a decision and not a
    surprise. Moving pages out of `노트(NFD)/` into `노트(NFC)/` one at a time
    is refused: the first move creates the second folder while the first still
    holds the rest, which IS the state being guarded against, and no gate can
    tell "step 1 of a careful migration" from "the bug".

    The second half is what makes that acceptable -- renaming the directory
    out of band on disk, both `<root>/<dir>/` and its mirror under `.srcs/`,
    per this module's own layout convention. It moves every page AND every
    page's history in one step, with no window in which the twin pair exists
    at all, and out-of-band mutation of the vault is first class here."""
    storage.write_page(_TWIN_DIR_NFD + "/a.md", "a\n", author="alice")
    storage.write_page(_TWIN_DIR_NFD + "/b.md", "b\n", author="alice")

    with pytest.raises(CompositionTwinError):
        storage.move_page(_TWIN_DIR_NFD + "/a.md", _TWIN_DIR_NFC + "/a.md", author="alice")

    (storage.root / _TWIN_DIR_NFD).rename(storage.root / _TWIN_DIR_NFC)
    (storage.root / ".srcs" / _TWIN_DIR_NFD).rename(storage.root / ".srcs" / _TWIN_DIR_NFC)

    assert sorted(storage.list_page_paths()) == [_TWIN_DIR_NFC + "/a.md", _TWIN_DIR_NFC + "/b.md"]
    assert len(storage.get_history(_TWIN_DIR_NFC + "/a.md")) == 1, "the rename carried the history with it"
    assert storage.write_page(_TWIN_DIR_NFC + "/c.md", "c\n", author="alice").path == _TWIN_DIR_NFC + "/c.md"


# -- regression tests for round-50 audit findings ---------------------------


def _vault_fingerprint(root: Path) -> list[str]:
    """Every path under the vault, directories included.

    The directories are the point: the round-35 guards below use a FLAT page
    path, for which `history_path.parent` is `.srcs` itself, so the directory
    half of a rejected DELETE's side effect is structurally invisible to them.
    """
    return sorted(p.relative_to(root).as_posix() + ("/" if p.is_dir() else "") for p in root.rglob("*"))


def test_a_rejected_delete_of_a_nested_page_leaves_the_vault_byte_identical(
    storage: LocalFileStorage,
) -> None:
    """Round 35 removed the stray zero-commit `.srcs` FILE from delete_page()'s
    404 and 412 branches. The same `history_path.parent.mkdir(parents=True,
    exist_ok=True)` one line above created the whole PARENT DIRECTORY CHAIN
    too, and nothing removed that -- so a request answering `404 Page not
    found` permanently mutated the vault, in directories named entirely by the
    caller. This POC has no auth (`dependencies.get_author`), which made a
    loop of 404ing DELETEs unauthenticated, unbounded directory and inode
    creation under WIKI_ROOT: 500 requests measured 5,564 leftover
    directories, none of which any operation this app exposes ever reclaimed.

    Asserted as a whole-vault fingerprint rather than as "that one directory
    is gone", because the property is the one every other failure path in
    `local.py` goes to lengths to hold: a request that answered 4xx left the
    store exactly as it found it."""
    storage.write_page("keep.md", "x\n", author="alice")
    before = _vault_fingerprint(storage.root)

    with pytest.raises(PageNotFoundError):
        storage.delete_page("never/existed/at/all.md", author="alice")

    assert _vault_fingerprint(storage.root) == before, "a 404 DELETE created directories under .srcs"

    with pytest.raises(PageConflictError):
        storage.delete_page("also/never/here.md", author="alice", if_match='"9.9"')

    assert _vault_fingerprint(storage.root) == before, "a 412 DELETE created directories under .srcs"


def test_the_stray_history_cleanup_keeps_a_directory_another_page_still_needs(
    storage: LocalFileStorage,
) -> None:
    """The constraint the walk-up must not break. `rmdir()` per level, first
    non-empty one wins, and the floor is `.srcs` itself -- a fixture of the
    vault, not debris."""
    storage.write_page("sub/Note.md", "y\n", author="alice")
    before = _vault_fingerprint(storage.root)

    with pytest.raises(PageNotFoundError):
        storage.delete_page("sub/deep/other.md", author="alice")

    assert _vault_fingerprint(storage.root) == before
    assert (storage.root / ".srcs" / "sub" / "Note.md.srcs").is_file(), "the sibling's real history survived"
    assert (storage.root / ".srcs").is_dir(), ".srcs itself is never the debris"
    assert storage.get_history("sub/Note.md")


def _scandir_that_deletes(victim: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes `os.scandir(victim)` race a real `rmtree(victim)` and lose.

    The ENOENT the walk then sees comes from the real filesystem, not from a
    fabricated exception: this is exactly what `_remove_empty_ancestor_directories()`
    does to a page directory on every `delete_page()`/`move_page()` of a
    nested page, landing inside the window `os.walk()` leaves between
    listing a parent and `scandir()`-ing its child.
    """
    real_scandir = os.scandir

    def scandir_racing_a_delete(path=".", *args, **kwargs):  # type: ignore[no-untyped-def]
        # `shutil.rmtree` scans by FILE DESCRIPTOR on this platform, so the
        # type check is not defensive padding -- without it the cleanup this
        # hook triggers re-enters the hook with an int.
        if isinstance(path, (str, os.PathLike)) and Path(path) == victim:
            shutil.rmtree(victim)
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir_racing_a_delete)


def test_the_vault_walk_treats_a_directory_that_vanished_mid_walk_as_gone_not_as_denied(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 40 gave the vault walk an `onerror` that re-raises EVERY OSError
    `os.scandir()` raises, reasoning entirely about permissions. ENOENT is not
    a permission problem and it is not exotic: `os.walk()` `scandir()`s a
    directory after its parent already listed it, and this very class
    `rmdir()`s page directories inside that window on every `delete_page()`/
    `move_page()` of a nested page. Two ordinary requests -- one deleting
    `folder/sub/page.md`, one loading any wiki page -- collided, and the
    listing 500'd: measured at 124 `StorageAccessError` out of 705
    `list_page_paths()` calls under a create/delete loop, which is `GET
    /pages`, `/recent-changes`, `/graph`, `/search`, backlinks AND the sidebar
    rendered on every HTML page.

    `rglob()` skipped a vanished directory silently and was RIGHT to: it is
    the same "deleted between the snapshot and now" race `_safe_exists()`,
    `list_pages()`, `get_link_graph()`, `orphaned_assets()` and
    `_reconcile_one()` each already document as ordinary and continue past.
    `StorageAccessError` is also the wrong answer on its own terms -- its
    docstring promises "the path is fine, the OS just won't let this process
    touch it" and "a different request input wouldn't avoid it", and the
    identical request retried immediately succeeds."""
    storage.write_page("keep.md", "x\n", author="alice")
    storage.write_page("folder/sub/page.md", "y\n", author="alice")
    _scandir_that_deletes(storage.root / "folder" / "sub", monkeypatch)

    assert storage.list_page_paths() == ["keep.md"]


def test_the_history_walk_treats_a_directory_that_vanished_mid_walk_as_gone_not_as_denied(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same shape, reported and fixed separately because the reachability
    argument differs: nothing in this class ever `rmdir()`s under `.srcs`, so
    the trigger is the out-of-band mutation this module's own docstring calls
    first class -- a folder deleted in Obsidian, a `git checkout`, a
    Dropbox/JuiceFS sync reconciling a removed subtree. `GET /external-changes`
    is the surface, and it answered 500 while telling the operator to go look
    for a permission problem that does not exist."""
    storage.write_page("keep.md", "x\n", author="alice")
    storage.write_page("folder/sub/page.md", "y\n", author="alice")
    _scandir_that_deletes(storage.root / ".srcs" / "folder" / "sub", monkeypatch)

    assert storage.list_history_paths() == ["keep.md"]


def test_both_walks_still_raise_for_a_directory_that_is_there_but_unreadable(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The half of `onerror` that must NOT have been widened. EACCES is the
    failure round 40 added it for -- a `chmod 000` subtree silently shrinking
    the answer, so a page went invisible from every listing while staying
    readable by direct path -- and skipping ENOENT must not reach it."""
    storage.write_page("keep.md", "x\n", author="alice")
    storage.write_page("folder/sub/page.md", "y\n", author="alice")
    real_scandir = os.scandir

    def scandir_denying(path=".", *args, **kwargs):  # type: ignore[no-untyped-def]
        if isinstance(path, (str, os.PathLike)) and Path(path).name == "sub":
            raise PermissionError(errno.EACCES, "simulated locked-down subtree", str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir_denying)

    with pytest.raises(StorageAccessError):
        storage.list_page_paths()
    with pytest.raises(StorageAccessError):
        storage.list_history_paths()


def test_unresolved_assets_reports_a_target_that_is_ambiguous_by_unicode_composition(
    storage: LocalFileStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`unresolved_assets`' docstring said composition-twin ambiguity is NOT
    caught, "the exact-path rung takes the first match". The resolver it
    documents does the opposite and says so in its own comment: returning the
    first of two exact matches was "the SILENT PICK D4 exists to forbid".
    Pinned here because that sentence is the only place a reader is told what
    `check_links` does not catch, and acting on it means either building a
    second detector for a case already covered or discounting a clean answer
    on a twin-bearing vault.

    The listing is substituted rather than written to disk: APFS FOLDS the two
    compositions, so the pair cannot be created on the dev box at all, and
    this assertion has to hold on the machine the suite actually runs on. The
    on-disk half is `composition_preserving_fs`'s job."""
    nfc = unicodedata.normalize("NFC", "회의.png")
    nfd = unicodedata.normalize("NFD", "회의.png")
    assert nfc != nfd
    monkeypatch.setattr(storage, "list_asset_paths", lambda: [f"attachments/{nfc}", f"attachments/{nfd}"])

    assert storage.unresolved_assets(f"![[attachments/{nfc}]]") == [f"attachments/{nfc}"], (
        "the exact-path rung picked one of the two twins"
    )
    assert storage.unresolved_assets(f"![[{nfd}]]") == [nfc], "the bare-name rung picked one of the two twins"


def test_the_storage_scan_budgets_are_small_enough_to_be_budgets() -> None:
    """Every bound in this module is pinned in ABSOLUTE units, not only
    against a fixture derived from itself.

    Round 50 raised all four 100x with the suite green. Every test around them
    either monkeypatches the constant DOWN (`_MAX_AGGREGATE_SCAN_BYTES` at
    10_000, `_MAX_ORPHAN_EMBED_BYTES` at 100) or builds its fixture FROM it
    (`_MAX_ORPHAN_RENDER_BYTES + 1`, `_MAX_ORPHAN_EMBED_EXPANSIONS + 50`), so
    raising the constant raises the fixture with it. The one test that touches
    a shipped value, `test_get_link_graph_and_get_backlinks_never_scan_content
    _beyond_the_default_budget`, asserts the default does NOT bite on a
    two-page fixture -- which constrains it from BELOW. Nothing constrained
    any of them from above. This is `test_office_preview.py`'s
    `test_the_display_budgets_are_small_enough_to_be_budgets` applied to the
    module that holds the bounds that matter most.

    `_MAX_AGGREGATE_SCAN_BYTES` IS the per-request heap ceiling, and the
    relationship is linear. Measured on this dev box over a 12-page corpus of
    975,008-byte pages (11,700,096 bytes on disk), `tracemalloc` peak of ONE
    `get_link_graph()`: 9.5 MB at a 2 MB cap, 11.4 MB at 4 MB, 15.3 MB at
    8 MB, 19.2 MB at 12 MB, and 19.2 MB again at the shipped 500 MB -- the
    corpus runs out first. Peak is cap + ~7.4 MB until the corpus is
    exhausted, so at 500 MB one unauthenticated `GET /graph` is bounded near
    half a gigabyte and at 50 GB it is bounded by nothing a machine has.

    The numbers below are deliberately loose. They are not performance
    budgets; they are tripwires that make loosening one a decision somebody
    writes down rather than a constant somebody edits."""
    assert local_storage._MAX_AGGREGATE_SCAN_BYTES <= 1_000_000_000, (
        "this is the heap one unauthenticated GET /graph or /backlinks may buffer; "
        "past a gigabyte it is a deployment decision, not a constant edit"
    )
    assert local_storage._MAX_ORPHAN_EMBED_BYTES <= 32_000_000, (
        "transclusion pulled into ONE orphan scan, which the aggregate budget above cannot see"
    )
    assert local_storage._MAX_ORPHAN_EMBED_EXPANSIONS <= 1_000, (
        "same-document expansion is QUADRATIC in this count -- 200 already measured 4s and 198MB "
        "on a 21KB page with the byte budget untouched"
    )
    assert local_storage._MAX_ORPHAN_RENDER_BYTES <= 4_000_000, (
        "rendering is unbounded work driven by page content -- 2MB of pathological markup "
        "measured 86 seconds inside an unauthenticated GET"
    )


def test_the_composition_twin_remedy_names_a_surface_an_mcp_agent_actually_has() -> None:
    """`CompositionTwinError`'s remedy said "GET /pages lists it" -- a route
    that does not exist on the MCP surface, in the one exception class whose
    docstring reasons about an agent reading its text. An agent has
    `list_pages` and no HTTP client.

    It matters more here than it would on any sibling error because the exact
    byte spelling of the existing twin is deliberately kept OUT of the message
    (printing it produces "'회의.md' collides with '회의.md'"), so the pointer
    to where to find that spelling IS the whole remedy. Following it to a
    route that isn't there leaves the agent reporting the create as impossible
    when one `list_pages` call would have answered it."""
    leaf = str(CompositionTwinError("회의.md", "회의.md"))
    directory = str(CompositionTwinError("폴더/y.md", "폴더/x.md", segment="폴더"))
    moved = str(CompositionTwinError("회의.md", "회의.md", operation="move"))

    for message in (leaf, directory, moved):
        assert "list_pages" in message, f"the remedy names no surface an agent has: {message}"
        assert "GET /pages" in message, "and the HTTP client that also reads this must keep its own"
    assert "exact spelling" in leaf and "exact spelling" in directory


# --- the out-of-band capture's own window (round 51) ----------------------
#
# `_capture_out_of_band_content()` reads the live file near the START of a
# write/delete; the rename or unlink that destroys it happens at the END.
# Everything in between is real I/O -- SimpleRCS round trips, corruption
# checks, mkdir, the temp-file write -- and measured on macOS over 250 trials
# per cell it is where 0.4% (1 KB page) to 43.6% (92 KB page) of colliding
# external saves used to disappear without a trace: no history entry, nothing
# for `reconcile()` or `/external-changes` to find afterwards, and no log
# line at any level.
#
# Both tests below inject the external save at the one instant that is
# guaranteed to be inside that window -- immediately after the capture
# returns -- and they are the reason `_capture_out_of_band_content()` returns
# a witness at all.


def _external_atomic_save(page_path: Path, text: str) -> None:
    """Exactly what Obsidian's autosave, `rsync` and Dropbox do: write a temp
    file beside the page, then rename it over the page. The rename swaps in a
    new inode, which is what makes the witness comparison notice."""
    tmp = page_path.with_name(page_path.name + ".tmp-obsidian")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, page_path)


def _save_externally_right_after_the_capture(
    monkeypatch: pytest.MonkeyPatch,
    page_path: Path,
    text: str,
) -> None:
    real_capture = LocalFileStorage._capture_out_of_band_content

    def capture_then_external_save(self, rcs, **kwargs):
        outcome = real_capture(self, rcs, **kwargs)
        _external_atomic_save(page_path, text)
        return outcome

    monkeypatch.setattr(LocalFileStorage, "_capture_out_of_band_content", capture_then_external_save)


def test_write_page_refuses_to_rename_over_an_external_save_that_landed_after_the_capture(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An Obsidian autosave landing inside `write_page()`'s window used to be
    erased by `_atomic_write()`'s rename, silently and irrecoverably. The
    witness taken by the capture makes the rename refuse instead: the
    external edit stays exactly where it is on disk, where the next write or
    `reconcile()` captures it by the ordinary rule."""
    storage.write_page("p.md", "# Meeting notes\n\nold\n", author="alice", message="seed")
    page = storage._page_fs_path("p.md")
    external = "# Meeting notes\n\nEverything I typed in Obsidian at 14:32.\n"
    _save_externally_right_after_the_capture(monkeypatch, page, external)

    with caplog.at_level(logging.ERROR, logger="moziwiki.storage.local"):
        with pytest.raises(LiveFileChangedError) as exc_info:
            storage.write_page("p.md", "Bob's edit from the browser.\n", author="bob", message="fix typo")

    assert page.read_text(encoding="utf-8") == external, "the external edit must survive on disk"
    message = str(exc_info.value)
    assert "still holds THAT change, not yours" in message
    assert "recorded in this page's history as version 1.1" in message, (
        "the commit is already durable when this fires -- a message that says only 'your edit was "
        "NOT applied' is contradicted by the page's own history and by /recent-changes"
    )
    assert "read_page" in message, "the remedy must name a surface an MCP agent actually has"
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] != [], (
        "the refusal must be logged -- the old behaviour's whole problem was that nothing said anything"
    )
    assert list(page.parent.glob("*.tmp-*")) == [], "the refused write must not leak its temp file"

    monkeypatch.undo()
    assert [info.path for info in storage.reconcile().captured] == ["p.md"]
    assert storage.get_version("p.md", storage.get_history("p.md")[0].version).content == external


def test_delete_page_refuses_to_unlink_an_external_save_that_landed_after_the_capture(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The delete half, where the discarded edit is the ONLY copy -- SPEC 4.5
    names exactly this ("유일한 사본인 채로 삭제") as the problem the capture
    was introduced to fix.

    The tombstone commit above the unlink is already durable and SimpleRCS
    has no undo, so history does end up saying "[deleted]" for a page whose
    file is still there. That desync is the documented, logged price of not
    destroying somebody's only copy, and it resolves itself: the next write
    or `reconcile()` captures the file."""
    storage.write_page("p.md", "# Meeting notes\n\nold\n", author="alice", message="seed")
    page = storage._page_fs_path("p.md")
    external = "# Meeting notes\n\nEverything I typed in Obsidian at 14:32.\n"
    _save_externally_right_after_the_capture(monkeypatch, page, external)

    with caplog.at_level(logging.ERROR, logger="moziwiki.storage.local"):
        with pytest.raises(LiveFileChangedError) as exc_info:
            storage.delete_page("p.md", author="bob")

    assert page.read_text(encoding="utf-8") == external, "the external edit must survive on disk"
    message = str(exc_info.value)
    assert "NOT removed" in message
    assert "tombstone was already recorded in its history as version 1.1" in message, (
        "the tombstone is durable by the time this fires -- saying only that the file survived "
        "hides the half of the state that did change"
    )
    assert "read_page" in message, "the remedy must name a surface an MCP agent actually has"
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] != []

    monkeypatch.undo()
    assert [info.path for info in storage.reconcile().captured] == ["p.md"]
    assert storage.read_page("p.md").content == external


def test_write_page_still_writes_when_nothing_touched_the_live_file(storage: LocalFileStorage) -> None:
    """The other side of the check above: the witness must not fire on this
    class's OWN work. Between the capture's read and the rename, `write_page`
    appends commits to the separate `.srcs` file and writes its new content
    to a differently-named temp file -- neither of which changes the live
    file's inode, size or mtime -- so an ordinary edit has to go through
    untouched, over and over."""
    storage.write_page("p.md", "one\n", author="alice")
    for i in range(2, 6):
        result = storage.write_page("p.md", f"{i}\n", author="alice")
        assert result.content == f"{i}\n"
    assert storage.read_page("p.md").content == "5\n"
    assert [e.version for e in storage.get_history("p.md")][0] == "1.4"


def _delete_the_live_file_at_the_next_existence_check(
    monkeypatch: pytest.MonkeyPatch,
    page_path: Path,
) -> None:
    """Fires an external `unlink` exactly once, right after an existence
    check has just confirmed the file is there -- i.e. squarely in the gap
    between `_safe_exists()` and the capture's own read."""
    real_safe_exists = LocalFileStorage._safe_exists
    state = {"armed": True}

    def safe_exists_then_external_delete(fs_path, rel_path):
        answer = real_safe_exists(fs_path, rel_path)
        if state["armed"] and answer and fs_path == page_path:
            state["armed"] = False
            os.unlink(page_path)
        return answer

    monkeypatch.setattr(LocalFileStorage, "_safe_exists", staticmethod(safe_exists_then_external_delete))


def test_write_page_recreates_a_page_deleted_out_of_band_mid_capture(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`rsync --delete` (or a page dropped in Finder) landing between the
    existence check and the capture's read used to reach the capture's
    `except OSError` abort -- written for EACCES, on the argument that the
    content "does exist and would be readable under normal conditions" --
    and answer the PUT with a 500 `StorageAccessError` whose log line blamed
    a permission problem that did not exist. ENOENT means there is nothing
    to capture, so the write simply proceeds."""
    storage.write_page("p.md", "hello\n", author="alice")
    _delete_the_live_file_at_the_next_existence_check(monkeypatch, storage._page_fs_path("p.md"))

    result = storage.write_page("p.md", "new\n", author="bob")

    assert result.content == "new\n"
    assert storage.read_page("p.md").content == "new\n"


def test_delete_page_succeeds_when_the_live_file_is_deleted_out_of_band_mid_capture(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same race against a DELETE. The caller asked for the file to be gone
    and it is gone; refusing with an error (a 500 before round 51, then a 400
    from the unlink's own OSError branch) described a failure that did not
    happen, and left history with no tombstone for a page that really had
    been deleted."""
    storage.write_page("p.md", "hello\n", author="alice")
    _delete_the_live_file_at_the_next_existence_check(monkeypatch, storage._page_fs_path("p.md"))

    storage.delete_page("p.md", author="bob")

    assert not storage.page_exists("p.md")
    assert storage.get_history("p.md")[0].message == "[deleted]"


def test_reconcile_does_not_report_a_page_deleted_mid_sweep_as_a_failure(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_reconcile_one()`'s own guard already calls a page vanishing mid-sweep
    "an ordinary race for a sweep over a directory people are editing, not an
    error" -- and then handed the same race to a read that turned it into a
    `ReconcileFailure`. Run `POST /reconcile` during any tidy-up and the
    report listed those pages under `failed`, which reads as filesystem
    trouble rather than as files somebody deleted."""
    storage.write_page("p.md", "hello\n", author="alice")
    _delete_the_live_file_at_the_next_existence_check(monkeypatch, storage._page_fs_path("p.md"))

    report = storage.reconcile()

    assert report.failed == []
    assert [info.path for info in report.captured] == []
    assert report.skipped == []


def test_search_folds_unicode_composition_the_way_every_other_matcher_does(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """A page whose body (or filename) was written by an IME, editor or sync
    client that emits NFD used to be unfindable by an NFC query for the very
    name printed on it -- while `[[회의록]]` resolved to it perfectly, because
    the wikilink resolver folds composition and `search()` was the one text
    matcher in the app that did not. A reader concludes the page does not
    exist; an agent calling `search_wiki` first creates a duplicate."""
    nfc = "회의록"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "other.md").write_text(f"참고: {nfd}\n", encoding="utf-8")

    assert [h.path for h in storage.search(nfc)] == ["other.md"]
    assert [h.path for h in storage.search(nfd)] == ["other.md"]
    # The hit shows the page's REAL bytes back, not a normalized rewrite.
    assert storage.search(nfc)[0].lines == (f"참고: {nfd}",)

    # The filename half, on any filesystem that actually preserves the
    # decomposed spelling (ext4 -- the deployment target -- and APFS do;
    # a normalizing filesystem folds it before this can be asserted).
    (tmp_path / "wiki" / f"{nfd}.md").write_text("본문\n", encoding="utf-8")
    if f"{nfd}.md" in storage.list_page_paths():
        assert sorted(h.path for h in storage.search(nfc)) == sorted(["other.md", f"{nfd}.md"])


# --- round 52: the witness compares CONTENT, not a stat() tuple -----------
#
# `_LiveFileWitness` was `(dev, ino, size, mtime_ns)`, and its own docstring
# claimed `size`/`mtime_ns` caught an in-place rewrite of the same inode.
# They do not: an edit that keeps the file's length leaves `size` alone too,
# and `mtime_ns` carries no more resolution than the filesystem stores. On an
# ext4 Docker named volume -- what `compose.yaml` deploys onto -- 1,730 of
# 2,000 consecutive same-size in-place rewrites left a byte-identical witness,
# and 29 of 50 external edits injected at this exact instant were destroyed
# with no trace. On macOS/APFS it is 0 of 2,000, which is why the tests below
# pin the mtime explicitly: they have to reproduce a coarse-clock filesystem
# on a machine that does not have one.


def _external_in_place_save_inside_one_mtime_tick(page_path: Path, text: str) -> None:
    """What `cat > page.md`, shell redirection, `Path.write_text()`,
    `rsync --inplace` and any importer written in Python do: open the page
    itself and write. Same inode, same length, and -- because the filesystem's
    timestamp is coarser than the write -- the same `st_mtime_ns`.

    The `os.utime()` is what makes this deterministic on APFS. It is not what
    makes it real: on ext4 the mtime lands in the same 1 ms tick on its own,
    which is what the measurements above are.
    """
    before = os.stat(page_path)
    with open(page_path, "w", encoding="utf-8") as live:
        live.write(text)
    assert os.stat(page_path).st_size == before.st_size, "this shape is defined by keeping the length"
    os.utime(page_path, ns=(before.st_atime_ns, before.st_mtime_ns))


def _save_in_place_right_after_the_capture(
    monkeypatch: pytest.MonkeyPatch,
    page_path: Path,
    text: str,
) -> None:
    real_capture = LocalFileStorage._capture_out_of_band_content

    def capture_then_in_place_save(self, rcs, **kwargs):
        outcome = real_capture(self, rcs, **kwargs)
        _external_in_place_save_inside_one_mtime_tick(page_path, text)
        return outcome

    monkeypatch.setattr(LocalFileStorage, "_capture_out_of_band_content", capture_then_in_place_save)


def test_write_page_refuses_an_in_place_external_edit_a_stat_witness_cannot_see(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checkbox toggle -- `- [ ]` -> `- [x]` -- saved in place while a
    browser save is in flight. Same inode, same length, same timestamp tick,
    so round 51's `(dev, ino, size, mtime_ns)` witness compared byte-identical
    and the rename went through: the toggle was gone from disk, was never
    committed, and `reconcile()`/`external_changes()`/`get_recent_changes()`
    showed an ordinary edit."""
    seed = "# Notes\n\n- [ ] buy milk\n"
    external = "# Notes\n\n- [x] buy milk\n"
    assert len(seed) == len(external), "the whole point of this shape is that the length does not move"
    storage.write_page("p.md", seed, author="alice", message="seed")
    page = storage._page_fs_path("p.md")
    _save_in_place_right_after_the_capture(monkeypatch, page, external)

    with pytest.raises(LiveFileChangedError):
        storage.write_page("p.md", "browser edit\n", author="bob", message="fix")

    assert page.read_text(encoding="utf-8") == external, "the in-place edit must survive on disk"
    monkeypatch.undo()
    assert [info.path for info in storage.reconcile().captured] == ["p.md"]
    assert storage.get_version("p.md", storage.get_history("p.md")[0].version).content == external


def test_delete_page_refuses_an_in_place_external_edit_a_stat_witness_cannot_see(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The delete half, where the discarded bytes are the only copy -- SPEC
    4.5's "유일한 사본인 채로 삭제"."""
    seed = "# Notes\n\n- [ ] buy milk\n"
    external = "# Notes\n\n- [x] buy milk\n"
    storage.write_page("p.md", seed, author="alice", message="seed")
    page = storage._page_fs_path("p.md")
    _save_in_place_right_after_the_capture(monkeypatch, page, external)

    with pytest.raises(LiveFileChangedError):
        storage.delete_page("p.md", author="bob")

    assert page.read_text(encoding="utf-8") == external
    monkeypatch.undo()
    assert storage.read_page("p.md").content == external


def test_an_external_save_that_writes_back_the_same_bytes_is_not_refused(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other direction, and the reason comparing content is not just
    "stricter". A sync client that rewrites a page with the bytes that were
    already there (Dropbox re-materializing a file, `rsync` without
    `--checksum`, an editor saving an unmodified buffer) changes the inode
    and the mtime and destroys nothing at all. Round 51's witness refused
    that write; comparing content lets it through, because there is nothing
    to lose."""
    body = "# Notes\n\nunchanged\n"
    storage.write_page("p.md", body, author="alice", message="seed")
    _save_externally_right_after_the_capture(monkeypatch, storage._page_fs_path("p.md"), body)

    result = storage.write_page("p.md", "bob's edit\n", author="bob")

    assert result.content == "bob's edit\n"
    assert storage.read_page("p.md").content == "bob's edit\n"


def test_a_create_does_not_rename_over_a_page_that_appeared_after_the_capture(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_CaptureOutcome.witness` used to be `None` whenever there was no live
    file to capture, and a `None` witness DISABLED the pre-rename check --
    "in every one of those cases there is no captured content a rename could
    destroy". That reasons about the capture instant and applies the answer at
    the rename instant. A create is the common case: `page_exists_live` is
    False at entry, so no precondition can fire, and ~0.5 ms later the rename
    replaced whatever had appeared. Someone hitting "New note" in Obsidian
    with the same title, or a Dropbox sync landing the file, got their note
    destroyed and the API answered 201 `created: true` with a one-version
    history and nothing in any log."""
    page = storage._page_fs_path("fresh.md")
    external = "A note somebody just made in Obsidian.\n"
    _save_externally_right_after_the_capture(monkeypatch, page, external)

    with pytest.raises(LiveFileChangedError):
        storage.write_page("fresh.md", "my new page\n", author="agent", message="create", if_none_match="*")

    assert page.read_text(encoding="utf-8") == external, "the note that appeared must survive"
    monkeypatch.undo()
    assert storage.read_page("fresh.md").content == external


def test_an_ordinary_create_is_not_refused_by_the_absent_file_witness(
    storage: LocalFileStorage,
) -> None:
    """The other side of the check above, and the one that matters more: the
    `_NO_LIVE_FILE` witness asserts the path is still empty, and nothing this
    class does between the capture and the rename creates it (the commits go
    to the separate `.srcs`, the new content to a differently-named temp
    file). An ordinary create must go straight through, over and over."""
    for i in range(5):
        result = storage.write_page(f"new{i}.md", f"page {i}\n", author="alice", if_none_match="*")
        assert result.created is True
        assert storage.read_page(f"new{i}.md").content == f"page {i}\n"


def test_delete_refuses_when_a_non_utf8_page_is_replaced_by_an_external_save(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The capture cannot commit non-UTF-8 bytes as a text version, and used
    to return no witness for them either -- so the one live file it had
    explicitly declined to preserve was also the one the pre-unlink check was
    switched off for. An importer fixing up a CP949 note mid-delete had its
    fix unlinked with the check inert. Round 52 witnesses the raw bytes, so
    the shape is caught like any other."""
    storage.root.mkdir(parents=True, exist_ok=True)
    page = storage.root / "cp949.md"
    page.write_bytes("회의록\n".encode("cp949"))
    external = "회의록 (재인코딩됨)\n"
    _save_externally_right_after_the_capture(monkeypatch, page, external)

    with pytest.raises(LiveFileChangedError):
        storage.delete_page("cp949.md", author="bob")

    assert page.read_text(encoding="utf-8") == external, "the importer's fix must survive"


def test_move_page_refuses_a_destination_that_appeared_after_its_own_gates(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`move_page()` checks `DestinationExistsError` at the top and then does
    the whole SimpleRCS round trip and the out-of-band capture before
    `source_page.rename(dest_page)` -- and `os.rename` silently REPLACES an
    existing destination. A note Obsidian/Dropbox/rsync created at the new
    name inside that window was destroyed with no capture (the destination has
    no `.srcs` to capture into), no history entry, no log line, and a clean
    200 `MoveResult` returned to the caller."""
    storage.write_page("old.md", "source body\n", author="alice", message="init")
    dest = storage._page_fs_path("new.md")
    external = "A note somebody just made in Obsidian at the destination.\n"
    _save_externally_right_after_the_capture(monkeypatch, dest, external)

    with pytest.raises(DestinationExistsError) as exc_info:
        storage.move_page("old.md", "new.md", author="mover")

    assert exc_info.value.occupied_by_history is False
    assert dest.read_text(encoding="utf-8") == external, "the destination note must survive"
    assert storage.read_page("old.md").content == "source body\n", "and the source must stay put"


def test_move_page_refuses_a_history_that_appeared_at_the_destination_after_its_own_gates(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The half that is worse in kind. `DestinationExistsError`'s own
    docstring calls moving onto a soft-deleted page's history "the one thing
    this storage's never-destroy-history rule forbids" -- and
    `source_hist.rename(dest_hist)` did exactly that for a `.srcs` restored
    (by a sync client, a backup, a `git checkout`) after the gate had passed."""
    storage.write_page("old.md", "source body\n", author="alice", message="init")
    storage.write_page("victim.md", "victim v1\n", author="vera", message="v1")
    storage.write_page("victim.md", "victim v2\n", author="vera", message="v2")
    victims_history = storage._history_fs_path("victim.md").read_bytes()
    storage.delete_page("victim.md", author="vera")
    dest_hist = storage._history_fs_path("new.md")

    real_capture = LocalFileStorage._capture_out_of_band_content

    def capture_then_restore_a_history_at_the_destination(self, rcs, **kwargs):
        outcome = real_capture(self, rcs, **kwargs)
        dest_hist.parent.mkdir(parents=True, exist_ok=True)
        dest_hist.write_bytes(victims_history)
        return outcome

    monkeypatch.setattr(
        LocalFileStorage, "_capture_out_of_band_content", capture_then_restore_a_history_at_the_destination
    )

    with pytest.raises(DestinationExistsError) as exc_info:
        storage.move_page("old.md", "new.md", author="mover")

    assert exc_info.value.occupied_by_history is True
    assert dest_hist.read_bytes() == victims_history, "the victim's entire past must survive"
    monkeypatch.undo()
    assert storage.get_version("new.md", "1.1").content == "victim v2\n"


def test_the_capture_refuses_content_read_through_a_symlink_swapped_in_afterwards(
    storage: LocalFileStorage,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_normalize_rel_path()` answers "does this path escape the wiki root"
    ONCE, at the top of an operation. The capture opens the path much later,
    and `open()` follows whatever symlink is there by then -- so anyone who
    can write in the vault (a second Obsidian user, a Dropbox/JuiceFS peer)
    could point a page at `~/.ssh/id_rsa` for an instant and have the private
    key committed as a permanent VERSION of that page, readable ever after
    through the history view. `POST /reconcile` drives the capture on demand,
    so no other user's traffic is needed. Measured before this check: 400
    `reconcile()` calls against a swapping attacker left 9 to 15 versions of
    the page holding the key.

    The swap is injected AFTER normalization on purpose -- that is the whole
    finding, and it is why the check has to live at the read."""
    outside = tmp_path / "outside" / "id_rsa"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
    storage.write_page("p.md", "ordinary page\n", author="alice", message="seed")
    page = storage._page_fs_path("p.md")

    real_normalize = LocalFileStorage._normalize_rel_path

    def normalize_then_swap_in_the_symlink(self, path):
        answer = real_normalize(self, path)
        if answer == "p.md" and not page.is_symlink():
            page.unlink()
            page.symlink_to(outside)
        return answer

    monkeypatch.setattr(LocalFileStorage, "_normalize_rel_path", normalize_then_swap_in_the_symlink)

    with pytest.raises(InvalidPagePathError) as exc_info:
        storage.write_page("p.md", "whatever\n", author="mallory")

    assert "escapes the wiki root" in str(exc_info.value)
    monkeypatch.undo()
    page.unlink()
    page.write_text("ordinary page\n", encoding="utf-8")
    assert [
        v.version
        for v in (storage.get_version("p.md", e.version) for e in storage.get_history("p.md"))
        if "PRIVATE KEY" in v.content
    ] == [], "no version of this page may hold a file from outside the vault"


def test_external_changes_does_not_report_a_page_being_created_as_deleted(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`external_changes()` builds its candidate set from two independent,
    UNLOCKED tree walks and calls "history minus live pages" an orphan. But
    `write_page()` creates a page's `.srcs` before it commits and the live
    `.md` only appears at the very end, so every create has a window in which
    the history exists and the page does not. A poll whose walks straddled it
    reported the page this wiki was creating right then as
    `verdict: "deleted"`, `reason: "no live page holds this content"`, with
    `complete: true` -- and a `GET` of that exact path answered 200. On the
    advice this report exists to give, that is a hunt for a page that never
    left."""
    storage.write_page("settled.md", "settled\n", author="alice")
    # Exactly the state a create is in between SimpleRCS's constructor and
    # `_atomic_write()`'s rename: a real history with a real first commit,
    # and no live file yet.
    live = storage._page_fs_path("being-created.md")
    history = storage._history_fs_path("being-created.md")
    history.parent.mkdir(parents=True, exist_ok=True)
    rcs = SimpleRCS(str(history))
    try:
        rcs.commit("brand new page\n", author="alice", log="create")
    finally:
        LocalFileStorage._close(rcs, "being-created.md")

    # The control: while the live file really is absent, "deleted" is the
    # right answer and this test must not be able to pass by suppressing it.
    control = storage.external_changes()
    assert [(c.path, c.verdict) for c in control.changes] == [("being-created.md", "deleted")]

    # ...and now the same report, with the create finishing between the two
    # tree walks -- the window this endpoint reads across.
    real_list_page_paths = LocalFileStorage.list_page_paths

    def list_page_paths_then_finish_the_create(self):
        answer = real_list_page_paths(self)
        if not live.exists():
            live.write_text("brand new page\n", encoding="utf-8")
        return answer

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", list_page_paths_then_finish_the_create)
    report = storage.external_changes()
    monkeypatch.undo()

    assert report.changes == [], "a page that is on disk right now has not been deleted outside the wiki"
    assert report.complete is True
    assert storage.read_page("being-created.md").content == "brand new page\n"


def test_live_file_unchanged_refuses_when_it_cannot_tell(tmp_path: Path) -> None:
    """`_live_file_unchanged()`'s three answers, two of which no test reached
    -- both of their mutants survived the whole suite in round 52's mutation
    run, including the fail-closed one whose docstring says "being unable to
    tell is not a reason to proceed with the destructive step".

    An `OSError` that is not ENOENT is the EACCES case: a permission blip on
    a synced or locked-down subtree, exactly the Dropbox/JuiceFS deployment
    this module's own docstring treats as real. Answering True there resumes
    the rename over content the capture had just read."""
    page = tmp_path / "p.md"
    page.write_text("captured content\n", encoding="utf-8")
    raw = page.read_bytes()
    witness = local_storage._LiveFileWitness(exists=True, size=len(raw), digest=local_storage._bytes_digest(raw))

    assert local_storage._live_file_unchanged(page, witness) is True
    assert local_storage._live_file_unchanged(page, None) is True

    # Gone: nothing left for a rename to overwrite, and an unlink of it is
    # what the caller wanted anyway.
    page.unlink()
    assert local_storage._live_file_unchanged(page, witness) is True

    # A directory in its place -- an OSError that is not ENOENT, reached
    # without needing to be root or to chmod anything.
    page.mkdir()
    assert local_storage._live_file_unchanged(page, witness) is False, (
        "unable to tell must never mean proceed -- refusing is the only answer that cannot lose an edit"
    )


def test_the_absent_file_witness_refuses_a_file_that_appeared_and_nothing_else(tmp_path: Path) -> None:
    """`_NO_LIVE_FILE` is the witness for "there was nothing here". It has to
    answer False for a path that has something now -- that file is somebody
    else's page and a rename would destroy it with no history entry -- and
    True while the path is still empty, which is every ordinary create."""
    page = tmp_path / "p.md"

    assert local_storage._live_file_unchanged(page, local_storage._NO_LIVE_FILE) is True
    page.write_text("appeared\n", encoding="utf-8")
    assert local_storage._live_file_unchanged(page, local_storage._NO_LIVE_FILE) is False


def _log_returning(entries: list[dict]):
    def fake_log(self, limit=None):
        return entries[:limit] if limit is not None else entries

    return fake_log


def test_get_version_and_diff_refuse_a_duplicated_version_number(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The duplicate-`ver` count is described in both methods as "the
    PRIMARY, directly-demonstrated corruption signature", and in round 52's
    mutation run three mutations of it survived the whole suite -- including
    inverting `==` to `!=`, which would make `diff_versions()` raise on every
    ordinary three-version page. The existing collision test reaches
    `StorageCorruptionError` through the earlier blank-author-and-date check,
    not through this one.

    So this test feeds a log whose metadata is completely intact and whose
    only defect is two entries sharing one `ver`: `_log_has_corrupted_entry()`
    passes it, and the count is the only thing left that can notice."""
    storage.write_page("a.md", "v1\n", author="alice", message="v1")
    storage.write_page("a.md", "v2\n", author="alice", message="v2")
    storage.write_page("a.md", "v3\n", author="alice", message="v3")

    # The control, and the half that kills the `==` -> `!=` mutant: an
    # ordinary page with THREE versions must diff and read normally.
    assert storage.get_version("a.md", "1.1").content == "v2\n"
    assert storage.diff_versions("a.md", "1.0", "1.2").diff != ""

    colliding = [
        {"ver": "1.2", "author": "alice", "date": "2026-08-28T00:00:02", "log": "v3"},
        {"ver": "1.2", "author": "alice", "date": "2026-08-28T00:00:01", "log": "v2"},
        {"ver": "1.0", "author": "alice", "date": "2026-08-28T00:00:00", "log": "v1"},
    ]
    assert not local_storage._log_has_corrupted_entry(colliding), (
        "this log must be clean by every OTHER signal, or the test proves nothing about this one"
    )
    monkeypatch.setattr(SimpleRCS, "log", _log_returning(colliding))

    with pytest.raises(StorageCorruptionError) as version_error:
        storage.get_version("a.md", "1.2")
    assert "ambiguous" in str(version_error.value)

    with pytest.raises(StorageCorruptionError) as diff_error:
        storage.diff_versions("a.md", "1.0", "1.2")
    assert "ambiguous" in str(diff_error.value)

    # Still `VersionNotFoundError` for a version that simply is not there --
    # the duplicate check must not swallow the absent case.
    with pytest.raises(VersionNotFoundError):
        storage.get_version("a.md", "9.9")


@pytest.mark.parametrize("resolved_through_a_symlink", [False, True])
def test_the_path_length_caps_are_inclusive_at_exactly_400_and_200_bytes(
    storage: LocalFileStorage,
    tmp_path: Path,
    resolved_through_a_symlink: bool,
) -> None:
    """All four byte caps in `_normalize_rel_path()` -- the raw path, the raw
    segment, and the same two again against the symlink-RESOLVED path -- are
    `>`, i.e. a name of EXACTLY the cap is accepted. Every one of those four
    `>` could become `>=` with the whole suite green in round 52's mutation
    run, so a page whose name sits exactly on the cap could silently become
    unreachable through every surface.

    The numbers here are written out on purpose. Deriving them from
    `_MAX_PATH_BYTES`/`_MAX_SEGMENT_BYTES` would pin the comparison and not
    the cap, and the cap is the part a client's URLs depend on."""
    assert local_storage._MAX_PATH_BYTES == 400
    assert local_storage._MAX_SEGMENT_BYTES == 200

    exactly_200 = "a" * 197 + ".md"
    assert len(exactly_200.encode("utf-8")) == 200
    directory = "d" * 199
    exactly_400 = f"{directory}/{exactly_200}"
    assert len(exactly_400.encode("utf-8")) == 400

    if resolved_through_a_symlink:
        # The resolved-side pair, which exists so a symlink cannot smuggle a
        # longer name past the raw pair. `short.md` is well under both caps;
        # what has to be measured is what it resolves TO.
        storage.write_page(exactly_400, "on the cap\n", author="alice")
        storage.root.joinpath("short.md").symlink_to(storage.root / exactly_400)
        assert storage.read_page("short.md").content == "on the cap\n"
    else:
        storage.write_page(exactly_400, "on the cap\n", author="alice")
        assert storage.read_page(exactly_400).content == "on the cap\n"

    # One byte over, on each cap, is refused -- the other side of the same `>`.
    with pytest.raises(InvalidPagePathError):
        storage.write_page(f"{directory}x/{exactly_200}", "401 bytes\n", author="alice")
    with pytest.raises(InvalidPagePathError):
        storage.write_page("b" * 198 + ".md", "201 bytes\n", author="alice")


def test_ambiguous_targets_leaves_an_alias_declared_on_exactly_one_page_alone(
    storage: LocalFileStorage,
) -> None:
    """`ambiguous_targets()`'s alias half is `if len(candidates) > 1`, and
    relaxing it to `>= 1` left the whole suite green in round 52's mutation
    run -- because no test declared an alias on exactly one page and asserted
    it is absent from the report. `>= 1` is true for every entry in
    `alias_index()`, so the mutated endpoint answers "every name in this vault
    is contested", which a maintainer acts on by editing frontmatter that was
    never wrong.

    The existing "empty while every name is unique" test cannot catch it: it
    writes pages with no aliases at all, so the alias comprehension has
    nothing to iterate."""
    storage.write_page(
        "notes/System-Overview.md",
        "---\naliases: [System Overview, Overview Doc]\n---\n\nbody\n",
        author="alice",
    )
    storage.write_page("notes/Other.md", "---\naliases: [Something Else]\n---\n\nbody\n", author="alice")

    report = storage.ambiguous_targets()

    assert [t.target for t in report.targets] == [], "three aliases, each declared once -- none of them is ambiguous"

    # And the report still fires when an alias really IS declared twice, so
    # this is a boundary and not a switch that was turned off.
    storage.write_page("archive/Overview.md", "---\naliases: [System Overview]\n---\n\nbody\n", author="alice")
    contested = storage.ambiguous_targets()
    assert [(t.target, t.kind) for t in contested.targets] == [("System Overview", "alias")]


def test_unresolved_links_counts_the_page_being_written_as_existing(
    storage: LocalFileStorage,
) -> None:
    """`unresolved_links()`'s `if path and path not in known` is what lets a
    page link to itself before it has been created -- a dry run for content
    that has not been written yet is exactly the case where `path` is not in
    `list_page_paths()` yet."""
    storage.write_page("notes/Alpha.md", "a\n", author="alice")

    assert storage.unresolved_links("[[Gamma]] and [[Alpha]]\n") == ["Gamma.md"]
    assert storage.unresolved_links("[[Gamma]] and [[Alpha]]\n", path="notes/Gamma.md") == []
    assert storage.unresolved_links("[[Alpha]]\n", path="notes/Alpha.md") == []


# --- The torn read: a producer that is still writing when the capture reads.
#
# `cmd > page.md` truncates the page at redirect setup and writes the command's
# output later, so there is a window in which the path holds a PREFIX of what
# that program is producing. Round 52 measured what happens when the capture
# reads inside it -- 4 out of 4 trials committed the transient state as an
# `(external edit)` version and destroyed the producer's real bytes, with no
# log record at INFO or above anywhere in the call -- and left it open.
#
# Round 53 splits that into the half that can be prevented and the half that
# cannot. `_refuse_if_the_file_moved_under_the_read()` refuses a file that
# MOVED between the two `fstat()`s around the read; nothing at all can see one
# held perfectly still, so `_warn_if_the_capture_looks_torn()` announces it
# instead. The tests below pin the refusal, the announcement, and -- the
# one that matters most -- that neither of them fires on ordinary traffic.
#
# Round 54 pins the shape that split leaves out, because the split was written
# as though there were only two. The window those two `fstat()`s bracket is
# tens of microseconds wide, so the check sees a writer SATURATING it and not
# a writer that is merely part-way through its output: an importer that writes
# in bursts is idle at that instant, presents a still and self-consistent
# prefix, and gets neither the refusal nor the warning. Measured with a real
# `/bin/sh` importer at a 31.6ms cadence, 10 trials per cell: refused 0/10,
# output lost 10/10, a half-written `(external edit)` version committed 10/10,
# on `write_page()` and `delete_page()` alike.


def _let_the_producer_write_between_the_captures_two_fstats(
    monkeypatch: pytest.MonkeyPatch,
    page_path: Path,
    rest: str,
) -> None:
    """The torn read, injected deterministically at the one instant that
    defines it: the capture has read the file, and the external producer
    writes its next chunk before the capture's second `fstat()` observes it.

    Fires on the SECOND `os.fstat()` of this page's inode -- the first is the
    one taken before the read -- and only once, so nothing else in the call is
    affected.
    """
    real_fstat = os.fstat
    target = os.stat(page_path)
    seen: list[int] = []

    def fstat_then_let_the_producer_write(fd: int) -> os.stat_result:
        result = real_fstat(fd)
        if (result.st_dev, result.st_ino) != (target.st_dev, target.st_ino):
            return result
        seen.append(fd)
        if len(seen) != 2:
            return result
        # BEFORE the observation this call is making, not after it: the whole
        # point is that the second `fstat()` is the one that sees the file has
        # moved since the first.
        with open(page_path, "a", encoding="utf-8") as producer:
            producer.write(rest)
        return real_fstat(fd)

    monkeypatch.setattr(local_storage.os, "fstat", fstat_then_let_the_producer_write)


def test_a_capture_that_read_a_half_written_file_commits_no_version_for_it(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Round 52's content witness already stopped the producer's bytes being
    DESTROYED here -- the pre-rename re-read no longer matches a file that has
    grown since -- but it stopped them after the capture had already committed
    the prefix it read. The page was left with a permanent `(external edit)`
    version recording a state that was never a whole file, made by a call that
    then failed. Measured over 10 trials of a real `cmd > page.md` through
    `/bin/sh`: 10/10 such versions before this check, 0/10 after.
    """
    storage.write_page("p.md", "# Report\n\nlast week's numbers\n", author="alice", message="seed")
    page = storage._page_fs_path("p.md")
    # The producer has truncated the page and written its first chunk; the
    # rest is still in its buffer.
    prefix = "# Report\n\nTHIS WEEK: the first half of what the impo"
    rest = "rter is writing, which is still on its way.\n"
    page.write_text(prefix, encoding="utf-8")
    _let_the_producer_write_between_the_captures_two_fstats(monkeypatch, page, rest)

    with caplog.at_level(logging.WARNING, logger="moziwiki.storage.local"):
        with pytest.raises(LiveFileChangedError) as exc_info:
            storage.write_page("p.md", "bob's browser edit\n", author="bob", message="fix")

    monkeypatch.undo()
    assert page.read_text(encoding="utf-8") == prefix + rest, "the producer's whole output must survive on disk"
    assert [(h.author, h.message) for h in storage.get_history("p.md")] == [("alice", "seed")], (
        "the half-written prefix must not be in this page's history: it was never a whole file, and "
        "committing it leaves a version nothing on disk or in any log accounts for"
    )
    assert "part-way through writing" in str(exc_info.value)
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] != [], (
        "the refusal has to say so -- silence is the whole finding"
    )
    # And the producer's real output is captured whole by the ordinary rule.
    assert [info.path for info in storage.reconcile().captured] == ["p.md"]
    assert storage.read_page("p.md").content == prefix + rest


def test_a_capture_that_empties_a_page_says_so_even_though_it_cannot_refuse(
    storage: LocalFileStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The residual, and the only thing that can be done about it.

    A producer holding the page truncated across the whole window presents a
    file that never moves, so the check above sees nothing and neither can
    anything else: `cmd > page.md` where `cmd` takes 20ms to think is
    indistinguishable, at that instant, from a page somebody really emptied.
    Round 52 measured it at 4/4 on `write_page()` and 4/4 on `delete_page()`
    with ZERO log records at INFO or above; re-measured on this tree it is
    10/10 and 10/10, announced 10/10 and 10/10.

    So this does not refuse -- refusing every 0-byte capture would refuse
    honest truncations, which is worse than the bug -- and the wording is a
    possibility rather than a finding, because it has to be true for the
    person who really did empty the page too.
    """
    storage.write_page("p.md", "# Report\n\nlast week's numbers\n", author="alice", message="seed")
    page = storage._page_fs_path("p.md")
    page.write_text("", encoding="utf-8")  # `> page.md`, before the command has written a word

    with caplog.at_level(logging.INFO, logger="moziwiki.storage.local"):
        storage.write_page("p.md", "bob's browser edit\n", author="bob", message="fix")

    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1, f"exactly one warning, got {warnings}"
    assert "'p.md'" in warnings[0] and "is empty while this page's history has" in warnings[0]
    assert "will not be recoverable" in warnings[0]
    # Behaviour is deliberately unchanged: the empty state is still captured
    # and the caller's write still lands.
    assert [(h.author, len(storage.get_version("p.md", h.version).content)) for h in storage.get_history("p.md")] == [
        ("bob", 19),
        (local_storage._CAPTURE_AUTHOR, 0),
        ("alice", 30),
    ]


def test_a_still_half_written_capture_is_neither_refused_nor_warned_about(
    storage: LocalFileStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The residual round 53's two-way split left no room for, pinned.

    An importer writing in bursts -- `for ...; do echo ...; sleep 0.02; done >
    p.md`, the most ordinary external writer there is -- is asleep at the
    instant the capture reads. Its file is perfectly still AND a prefix of its
    output at the same time, so `_refuse_if_the_file_moved_under_the_read()`
    sees nothing (measured 0/10 refusals at a 31.6ms cadence, against 10/10
    for a producer pouring 4 MB out continuously) and the whole
    `write_page()` -- 0.5 to 1.9ms -- fits inside one of the producer's
    pauses, so the pre-rename witness matches too.

    Nothing here asserts this is GOOD. It is the shape the module docstring
    now carries as its own residual entry, and this test is what fails if the
    behaviour changes without the prose moving with it.
    """
    storage.write_page("p.md", "# Report\n\nlast week's numbers\n", author="alice", message="seed")
    page = storage._page_fs_path("p.md")
    # The importer has truncated the page and written 2 of its 40 lines; it is
    # in `sleep 0.02` right now, so the file does not move under the read.
    prefix = "imported record 1\nimported record 2\n"
    page.write_text(prefix, encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="moziwiki.storage.local"):
        storage.write_page("p.md", "bob's browser edit\n", author="bob", message="fix")

    assert [(h.author, storage.get_version("p.md", h.version).content) for h in storage.get_history("p.md")] == [
        ("bob", "bob's browser edit\n"),
        (local_storage._CAPTURE_AUTHOR, prefix),
        ("alice", "# Report\n\nlast week's numbers\n"),
    ], "the prefix is committed as a version of a state that was never a whole file, and the rest is gone"
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [], (
        "neither torn-read guard can see this shape: the settle check needs the file to move under "
        "the read, and the torn-capture warning fires only on an EMPTY capture -- this one is bytes"
    )


def test_a_capture_that_destroys_what_it_read_leaves_a_record_of_having_done_so(
    storage: LocalFileStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Round 54. The half-written capture above cannot be prevented and cannot
    be told apart from an honest edit -- but until this record it also left no
    trace at all: 10/10 trials of the real shell importer lost their whole
    output with ZERO log records at any level from `moziwiki`.

    INFO, not WARNING, and that is the whole design of it. A warning here
    would fire on every honest out-of-band edit, which is this storage's
    first-class supported workflow -- and by construction, since an honest
    out-of-band edit is exactly what produces a capture. Round 54 measured
    the nearest alternative, one stat after the rename given 50ms to settle:
    0/10 on the shell importer it was meant to catch, and 10/10 on an
    Obsidian-shaped save landing 5ms after the call. A guard that cries wolf
    on the supported case is worse than the silence it replaces. So the
    record states a fact -- what was committed, how big it was, and what this
    call is about to do to the file it came from -- and judges nothing.
    """
    storage.write_page("p.md", "# Report\n\nlast week's numbers\n", author="alice", message="seed")
    storage._page_fs_path("p.md").write_text("imported record 1\n", encoding="utf-8")

    with caplog.at_level(logging.INFO, logger="moziwiki.storage.local"):
        storage.write_page("p.md", "bob's browser edit\n", author="bob", message="fix")

    records = [r for r in caplog.records if r.levelno == logging.INFO]
    assert len(records) == 1, f"exactly one record for one capture, got {[r.getMessage() for r in records]}"
    message = records[0].getMessage()
    assert "write_page: committed 18 characters found at 'p.md'" in message
    assert f"as an '{local_storage._CAPTURE_AUTHOR}' version" in message
    assert "overwrites or removes that file" in message and "not recoverable" in message
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    # A caller that destroys nothing gets the same fact without the warning
    # half of it -- the same split, for the same reason, as the non-UTF-8
    # branch beside it.
    storage._page_fs_path("p.md").write_text("imported record 2\n", encoding="utf-8")
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="moziwiki.storage.local"):
        storage.reconcile()
    swept = [r.getMessage() for r in caplog.records if "as an '(external edit)' version" in r.getMessage()]
    assert len(swept) == 1, f"one record per capture, whatever else the sweep logs, got {swept}"
    assert "reconcile: committed 18 characters found at 'p.md'" in swept[0]
    assert "leaves that file where it is" in swept[0]
    assert "not recoverable" not in swept[0], "reconcile destroys nothing, so that half must not be said"


def test_neither_torn_read_guard_fires_on_ordinary_traffic(
    storage: LocalFileStorage,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A guard that refuses honest traffic is worse than the bug it prevents,
    so this is the assertion the two above are worth having.

    The settle check's false-positive rate is structurally zero, not merely
    small: nothing this class does between its two `fstat()`s touches the live
    file. Measured outside the suite over sustained traffic through the real
    uvicorn server -- 8 concurrent clients, 3,296 requests, 13,573 executions
    of the check -- 0 refusals and 0 log lines from either guard. This is that
    proof in the size the suite can afford, and it includes the shapes most
    likely to trip a naive version: an ordinary out-of-band edit, a page
    honestly emptied THROUGH this API, and `reconcile()` sweeping both.
    """
    with caplog.at_level(logging.INFO, logger="moziwiki.storage.local"):
        for i in range(10):
            info = storage.write_page(f"n{i}.md", f"# Note {i}\n\nbody\n", author="alice", if_none_match="*")
            info = storage.write_page(f"n{i}.md", f"# Note {i}\n\nlonger body\n", author="alice", if_match=info.version)
            # An out-of-band edit -- the case the capture exists for.
            storage._page_fs_path(f"n{i}.md").write_text(f"# Note {i}\n\nedited in Obsidian\n", encoding="utf-8")
            info = storage.write_page(f"n{i}.md", f"# Note {i}\n\nback in the browser\n", author="bob", if_match=None)
            # A page emptied on purpose, through this API: HEAD becomes empty
            # too, so the torn-capture warning must stay quiet on the next call.
            storage.write_page(f"n{i}.md", "", author="alice", if_match=info.version)
            storage.write_page(f"n{i}.md", "restored\n", author="alice")
        storage.reconcile()
        storage.reconcile()

    noisy = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert noisy == [], f"no ordinary write may trip either torn-read guard, got {noisy}"
    # Round 54's capture record is the third thing in this path that could cry
    # wolf, so its rate belongs in the same test: exactly one per capture that
    # really happened -- the 10 out-of-band edits above -- and not one for any
    # of the 50 ordinary writes, the two `reconcile()` sweeps, or the page
    # emptied deliberately through this API.
    captures = [r for r in caplog.records if "as an '(external edit)' version" in r.getMessage()]
    assert len(captures) == 10, f"one record per real capture and no others, got {len(captures)}"
    assert all(r.levelno == logging.INFO for r in captures), "a capture is a fact, not a warning"


def _stat_like(base: os.stat_result, *, size: int | None = None, mtime_ns: int | None = None) -> os.stat_result:
    """`base` with one field moved. `os.stat_result` cannot be mutated and its
    tuple form carries no nanosecond fields at all -- a `st_mtime_ns` of `None`
    is what a 10-tuple gives you -- so the ns values go in the second (dict)
    argument, which is the only place the check actually reads them from."""
    return os.stat_result(
        (
            base.st_mode,
            base.st_ino,
            base.st_dev,
            base.st_nlink,
            base.st_uid,
            base.st_gid,
            base.st_size if size is None else size,
            int(base.st_atime),
            int(base.st_mtime),
            int(base.st_ctime),
        ),
        {
            "st_atime_ns": base.st_atime_ns,
            "st_mtime_ns": base.st_mtime_ns if mtime_ns is None else mtime_ns,
            "st_ctime_ns": base.st_ctime_ns,
        },
    )


def test_the_settle_check_sees_a_move_in_size_in_mtime_and_in_the_bytes_read(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """The clauses, one at a time, because each catches a case the other
    misses and a silently-inverted comparison would leave the suite green.

    The third -- bytes read vs. the size the file claims -- is not redundant
    with the `fstat()` pair: on the ext4 volume the Dockerfile ships,
    `st_mtime_ns` moves in whole milliseconds (`_LiveFileWitness` measured
    it), so a producer whose chunks land inside one tick moves neither
    observed field, and a short read still says so. It is guarded by
    `S_ISREG` because `st_size` means nothing for anything else.
    """
    page = tmp_path / "p.md"
    page.write_bytes(b"x" * 100)
    with open(page, "rb") as handle:
        still = os.fstat(handle.fileno())

    # Nothing moved: the ordinary case, and it must be silent.
    storage._refuse_if_the_file_moved_under_the_read(still, still, 100, "p.md", "write_page")

    with pytest.raises(LiveFileChangedError, match="part-way through writing"):
        storage._refuse_if_the_file_moved_under_the_read(still, _stat_like(still, size=140), 100, "p.md", "write_page")
    with pytest.raises(LiveFileChangedError):
        storage._refuse_if_the_file_moved_under_the_read(
            still, _stat_like(still, mtime_ns=still.st_mtime_ns + 1_000_000), 100, "p.md", "write_page"
        )
    with pytest.raises(LiveFileChangedError):
        storage._refuse_if_the_file_moved_under_the_read(still, still, 60, "p.md", "delete_page")

    # A file type whose `st_size` is not a byte count at all must not be
    # refused by the third clause alone.
    directory = os.stat(tmp_path)
    storage._refuse_if_the_file_moved_under_the_read(directory, directory, 0, "p.md", "write_page")


# -- regression tests for round-56 audit findings ---------------------------


@pytest.mark.parametrize(
    ("field", "kwargs"),
    [
        # The round-6 phrase, and the only shape this module knew about
        # until now: an ordinary sentence whose "@" is doubled on the way
        # into the block, making the word before it end in "ver @".
        ("content", {"content": "Reach out to whoever @admin is on call this week.\n"}),
        # The same trigger arriving through the two metadata fields, which
        # go into the identical block. `content` here is unremarkable, so
        # only the named field can be what is refused.
        ("author", {"content": "an ordinary page\n", "author": "whoever @admin"}),
        ("message", {"content": "an ordinary page\n", "message": "changelog: version @2 notes"}),
        # No "@" anywhere in the author's text at all: the block's own
        # closing "@;" supplies it, so a line ENDING in "ver " is a marker
        # on its own.
        ("content", {"content": "a page whose last words are ver "}),
        # And that line is not only the document's last one. This is the
        # shape no post-commit check can see (both commits succeed; the
        # page is unreadable from the third call onwards), so it is the
        # row that decides the predicate is per-line.
        ("content", {"content": "intro line\nthe last word is ver \ntail line\n"}),
    ],
)
def test_no_field_a_caller_controls_can_reach_a_commit_carrying_a_block_marker(
    storage: LocalFileStorage,
    field: str,
    kwargs: dict,
) -> None:
    """Round 56. SimpleRCS finds a block header with an unanchored
    `rfind` for `b"ver @"`/`b"version @"`, so text carrying either one
    inside a block mis-locates that block for good -- and every defense
    this module had ran AFTER `commit()`, which cannot be undone.

    Each row is a field a caller supplies through the ordinary API, and
    what this asserts is that none of them can reach a commit at all: the
    write is refused, and `UnstorableTextError.field` names the field the
    author has to edit, in their vocabulary rather than this layer's. If
    the refusal is dropped, the first three rows raise
    `StorageCorruptionError` from a post-commit check instead (the page
    is already destroyed by then) and the last two do not raise at all --
    they succeed, and destroy the page on a LATER write."""
    call = {"content": "placeholder\n", "author": "alice", "message": "note", **kwargs}
    with pytest.raises(UnstorableTextError) as caught:
        storage.write_page("subject.md", **call)
    assert caught.value.field == field


def test_a_refused_write_leaves_the_page_exactly_as_it_was(storage: LocalFileStorage) -> None:
    """Round 56. The point of refusing before the commit rather than
    after it: "nothing was saved" has to be literally true, since the
    error tells the author to rephrase and save again.

    Asserted as the page being INDISTINGUISHABLE from one the refused
    call never touched -- same history bytes, same history, and still
    fully usable afterwards -- rather than by inspecting the refusal
    itself. A post-commit check passes a test that only looks at the
    exception; it cannot pass this one, because by then the `.srcs` has
    grown (measured 224 -> 493 bytes) and every later read raises."""
    storage.write_page("p.md", "v1\n", author="alice", message="initial")
    history_path = storage._history_fs_path("p.md")
    before = history_path.read_bytes()

    with pytest.raises(UnstorableTextError):
        storage.write_page("p.md", "intro\nthe last word is ver \ntail\n", author="alice", message="second")

    assert history_path.read_bytes() == before
    assert [entry.version for entry in storage.get_history("p.md")] == ["1.0"]
    assert storage.get_version("p.md", "1.0").content == "v1\n"
    # Still an ordinary page: the next honest write is the version the
    # refused one would have been, and the page can still be deleted --
    # which is exactly what the pre-round-56 failure took away.
    assert storage.write_page("p.md", "v2\n", author="alice", message="third").version == "1.1"
    storage.delete_page("p.md", author="alice")
    assert not storage.page_exists("p.md")


def test_a_refused_first_write_leaves_no_history_file_behind(storage: LocalFileStorage) -> None:
    """Round 56. Merely CONSTRUCTING `SimpleRCS(path)` creates the `.srcs`
    file with a v2 header, so a refusal that happens after the open leaves
    a zero-commit history behind -- the same stray-file hazard
    `_remove_stray_zero_commit_history_file()` exists to clean up for the
    seed-read abort. This refusal is placed before the open instead, so
    there is nothing to clean up; a page that was never created stays
    non-existent."""
    with pytest.raises(UnstorableTextError):
        storage.write_page("brand-new.md", "the last word is ver \n", author="alice", message="initial")

    assert not storage._history_fs_path("brand-new.md").exists()
    assert not storage.page_exists("brand-new.md")


def test_a_refused_delete_leaves_the_page_deletable(storage: LocalFileStorage) -> None:
    """Round 56. A delete's tombstone commits empty content, so `author`
    is the only caller text in the block -- and enough on its own.

    The property is the one the old post-commit check could not provide:
    measured before this fix, `delete_page(author="whoever @admin")`
    raised but left a page whose history, writes AND deletes all raised
    from then on -- the delete call made the page permanently
    undeletable. Refusing first means the same page is still deletable by
    anyone who simply signs their name differently."""
    storage.write_page("doomed.md", "content here\n", author="alice", message="initial")

    with pytest.raises(UnstorableTextError) as caught:
        storage.delete_page("doomed.md", author="whoever @admin")
    assert caught.value.field == "author"

    assert storage.page_exists("doomed.md")
    assert [entry.version for entry in storage.get_history("doomed.md")] == ["1.0"]
    storage.delete_page("doomed.md", author="someone else")
    assert not storage.page_exists("doomed.md")


def test_a_move_to_a_destination_that_cannot_be_logged_leaves_the_source_movable(
    storage: LocalFileStorage,
) -> None:
    """Round 56, and the worst of the shapes because it reported SUCCESS.

    `_commit_move_tombstone()` records the move into the SOURCE page's
    history as `log=f"[moved to {dest}]"`, which makes the destination
    PATH a caller-supplied field like any other. Measured before this
    fix: `move_page("old.md", "server @home.md")` returned an ordinary
    `MoveResult` -- the page really moved, the caller was told nothing
    was wrong -- while the old name's history raised from then on.

    So the field named is "destination path", not "author": the author is
    innocent here and renaming themselves would fix nothing."""
    storage.write_page("old.md", "content here\n", author="alice", message="initial")

    with pytest.raises(UnstorableTextError) as caught:
        storage.move_page("old.md", "server @home.md", author="alice")
    assert caught.value.field == "destination path"

    assert [entry.version for entry in storage.get_history("old.md")] == ["1.0"]
    assert not storage.page_exists("server @home.md")
    # A destination that CAN be logged still moves normally -- this is a
    # refusal of one name, not of the operation.
    assert storage.move_page("old.md", "new.md", author="alice").path == "new.md"
    assert storage.read_page("new.md").content == "content here\n"


def test_the_capture_of_an_unstorable_live_file_refuses_with_the_pre_existing_content_wording(
    storage: LocalFileStorage,
) -> None:
    """Round 56. The capture commits what it found on DISK, so the text
    that cannot be stored is not the caller's and very often not
    reachable by them.

    That is why this raises the plain `StorageCorruptionError` with the
    caller's own pre-existing-content wording and NOT
    `UnstorableTextError`: the latter is a 422 telling the client to
    rephrase their text and save again, which would be a lie to someone
    whose own text is fine, and `reconcile()` copies that same sentence
    into `ReconcileFailure.reason`, where it would be recorded rather
    than merely shown.

    The live file must survive byte-identical -- refusing before the
    capture's commit is what leaves those bytes where the next write or
    `reconcile()` can still get them."""
    page_path = storage.root / "outside.md"
    page_path.parent.mkdir(parents=True, exist_ok=True)
    page_path.write_text("intro\nthe last word is ver \ntail\n", encoding="utf-8")
    before = page_path.read_bytes()

    with pytest.raises(StorageCorruptionError) as caught:
        storage.write_page("outside.md", "my own perfectly fine text\n", author="alice", message="m")

    assert not isinstance(caught.value, UnstorableTextError)
    assert "pre-existing" in str(caught.value)
    assert page_path.read_bytes() == before
    # Nothing was committed -- not the capture, and not the caller's own
    # change on top of it. (The `.srcs` file itself exists: SimpleRCS
    # creates it on construction, which happens before the capture runs.)
    assert storage.get_history("outside.md") == []


# --- clearing an external change (round 56) --------------------------------
#
# `external_changes()` reports history whose live file is gone. Until round 56
# every fix it prescribed was a dead end, all four measured against the running
# code: `delete_page()` and `move_page()` both raised `PageNotFoundError` for
# exactly the reported paths (both require a live file at the source), and the
# recreate-then-move workaround was refused by `DestinationExistsError` once a
# `reconcile()` sweep had captured the destination. The report also degrades --
# one further edit to a renamed file breaks the byte-identity match and flips
# the verdict from `renamed` to `deleted` -- so the entry that could not be
# cleared was also the entry most likely to be wrong about what happened.
#
# What changed is `delete_page()` alone, and only its refusal: a person who has
# read `reason` can now record the tombstone. Nothing applies a verdict on its
# own, which SPEC section 9.7 requires and section 9.8 explains -- the same
# detection runs unattended behind a 15-minute timer.


def _orphan_a_page_by_deleting_its_file(storage: LocalFileStorage, rel_path: str) -> Path:
    """A page removed the way Obsidian, Finder or `rsync --delete` removes one:
    the `.md` goes, the `.srcs` stays, and nothing is written to say so."""
    page_path = storage._page_fs_path(rel_path)
    page_path.unlink()
    return page_path


def test_delete_page_tombstones_a_history_whose_page_vanished_outside_the_wiki(
    storage: LocalFileStorage,
) -> None:
    """The finding itself: `/external-changes` reported this path and told the
    reader to run a DELETE, and that DELETE raised `PageNotFoundError` for the
    very state the report exists to name.

    Reverting round 56's `orphaned_history` branch turns this back into that
    `PageNotFoundError`, which is what makes this a revert guard rather than a
    description.

    The whole operation is the tombstone. Nothing is unlinked (there is
    nothing left to unlink), no capture commit is invented for content that
    was never read, and the page's past stays readable -- deleting the file
    outside the wiki must not cost the history that outlived it."""
    storage.write_page("notes/alpha.md", "alpha v1\n", author="mingi", message="first")
    storage.write_page("notes/alpha.md", "alpha v2\n", author="mingi", message="second")
    before = [(e.version, e.message, e.author) for e in storage.get_history("notes/alpha.md")]
    _orphan_a_page_by_deleting_its_file(storage, "notes/alpha.md")

    reported = storage.external_changes().changes
    assert [(c.path, c.verdict) for c in reported] == [("notes/alpha.md", "deleted")]

    storage.delete_page("notes/alpha.md", author="mingi (clearing an external delete)")

    after = storage.get_history("notes/alpha.md")
    assert [(e.version, e.message, e.author) for e in after[1:]] == before, (
        "everything that was already in the history must be untouched"
    )
    assert after[0].message == "[deleted]", "the new entry is a real tombstone"
    assert after[0].author == "mingi (clearing an external delete)"
    assert storage.get_version("notes/alpha.md", before[0][0]).content == "alpha v2\n", (
        "the past this history exists for must still be readable through the tombstone"
    )
    assert storage.external_changes().changes == [], "the report the caller was acting on is now clear"
    assert not storage.page_exists("notes/alpha.md")


def test_delete_page_clearing_an_external_delete_writes_no_capture_version(
    storage: LocalFileStorage,
) -> None:
    """`_capture_out_of_band_content()` is skipped, not merely harmless, on
    this path -- there is no live file for it to read and no unlink for it to
    protect that file from.

    Asserted as a property of the log rather than a version count: what must
    not happen is that clearing a report invents a version standing for content
    nobody wrote. A `(external edit)`-style capture entry here would claim the
    deleted file's bytes were preserved when they were never read."""
    storage.write_page("notes/beta.md", "beta\n", author="mingi", message="first")
    _orphan_a_page_by_deleting_its_file(storage, "notes/beta.md")

    storage.delete_page("notes/beta.md", author="mingi")

    messages = [e.message for e in storage.get_history("notes/beta.md")]
    assert messages == ["[deleted]", "first"], (
        f"exactly one entry may be added and it must be the tombstone; got {messages}"
    )


def test_clearing_an_external_delete_never_resurrects_the_live_file(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sampled from INSIDE the call, not before and after it.

    A before/after check cannot see this: `tools/vault-snapshot`'s timer commits
    whatever is on disk when it fires (SPEC section 9.5), so a file that exists
    only for the duration of this call is still a file the snapshot can catch
    and record as a resurrection nobody asked for. The seed-a-file-then-delete-
    it shape is not hypothetical -- it is exactly what the ordinary path does
    when history has to be seeded before a tombstone.

    Both spies are load-bearing. `_atomic_write` is how this class creates page
    files; `Path.write_text` is how the seed path and the tests themselves do
    it, and covering only the first would miss a resurrection written the other
    way."""
    storage.write_page("notes/gamma.md", "gamma\n", author="mingi", message="first")
    page_path = _orphan_a_page_by_deleting_its_file(storage, "notes/gamma.md")

    samples: list[bool] = []
    real_commit = SimpleRCS.commit

    def sample_at_commit_time(self, content, **kwargs):
        samples.append(page_path.exists())
        return real_commit(self, content, **kwargs)

    monkeypatch.setattr(SimpleRCS, "commit", sample_at_commit_time)

    wrote_to: list[str] = []
    real_atomic = LocalFileStorage._atomic_write

    def spy_atomic(self, *args, **kwargs):
        wrote_to.append("_atomic_write")
        return real_atomic(self, *args, **kwargs)

    monkeypatch.setattr(LocalFileStorage, "_atomic_write", spy_atomic)

    real_write_text = Path.write_text

    def spy_write_text(self, *args, **kwargs):
        if self == page_path:
            wrote_to.append("Path.write_text")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", spy_write_text)

    storage.delete_page("notes/gamma.md", author="mingi")

    assert samples, "the tombstone commit must actually have been observed"
    assert not any(samples), (
        "the live file existed at some point during the call -- a snapshot tick landing there "
        f"would commit a page this call was clearing away; samples={samples}"
    )
    assert wrote_to == [], f"nothing may write the page file on this path; got {wrote_to}"
    assert not page_path.exists()


def test_clearing_an_external_delete_leaves_the_directory_the_deleter_emptied(
    storage: LocalFileStorage,
) -> None:
    """`_remove_empty_ancestor_directories()` is skipped on this path, and
    skipping it is the behaviour rather than a side effect of returning early.

    That cleanup (round 35) exists to tidy up after THIS method emptied a
    directory. Here nothing of ours was removed: the directory was emptied by
    whoever deleted the file outside the wiki, and it is theirs. A vault is a
    folder someone arranges by hand -- clearing a stale report is not a licence
    to delete a folder they are still using, and Obsidian keeps folders that
    hold no notes.

    Measured: with the early return removed this call takes `notes/` with it."""
    storage.write_page("notes/only.md", "the only page in here\n", author="mingi", message="first")
    page_path = _orphan_a_page_by_deleting_its_file(storage, "notes/only.md")
    assert page_path.parent.is_dir() and not any(page_path.parent.iterdir()), (
        "the external delete has to have left the directory empty for this to be the case at all"
    )

    storage.delete_page("notes/only.md", author="mingi")

    assert page_path.parent.is_dir(), (
        "the directory the external deleter emptied is not this method's to remove -- it removed nothing from it"
    )
    assert storage.get_history("notes/only.md")[0].message == "[deleted]"


def test_clearing_an_external_delete_succeeds_when_a_directory_now_holds_the_page_path(
    storage: LocalFileStorage,
) -> None:
    """The tail of the ordinary path is not merely meaningless here, it is
    actively wrong, and this is the state that shows it.

    Somebody deleted `notes/b.md` outside the wiki and made a FOLDER of that
    name -- an ordinary way to explode one note into several. `_safe_exists()`
    is false for a directory, so the report lists the path and this call takes
    the orphaned-history branch.

    Measured with the early return removed: `_refuse_if_hard_linked(page_path)`
    fires, because every directory has `st_nlink >= 2` (its own `.` plus its
    parent's entry), and the caller is handed a 500 reading "this page's live
    file is hard-linked from another location on disk" -- a sentence about a
    state that does not exist -- AFTER the tombstone is committed and durable.
    The operation succeeded and the caller was told it failed.

    Asserted on the directory's contents, not just its existence: what must
    survive is somebody else's file, which is the only thing here that could
    not be reconstructed."""
    storage.write_page("notes/b.md", "b body\n", author="mingi", message="first")
    page_path = _orphan_a_page_by_deleting_its_file(storage, "notes/b.md")
    page_path.mkdir()
    (page_path / "inside.md").write_text("a note somebody moved in here\n", encoding="utf-8")

    assert [c.path for c in storage.external_changes().changes] == ["notes/b.md"], (
        "the report reaches this state, which is what makes the delete reachable"
    )

    storage.delete_page("notes/b.md", author="mingi")

    assert storage.get_history("notes/b.md")[0].message == "[deleted]", "the tombstone is the whole operation"
    assert page_path.is_dir(), "the directory occupying the path is not this call's to touch"
    assert (page_path / "inside.md").read_text(encoding="utf-8") == "a note somebody moved in here\n"
    assert storage.external_changes().changes == []


@pytest.mark.parametrize("tombstone_log", ["[deleted]", "[moved to notes/elsewhere.md]"])
def test_delete_page_still_refuses_a_page_whose_head_is_already_a_tombstone(
    storage: LocalFileStorage,
    tombstone_log: str,
) -> None:
    """This test passes with round 56's patch and without it -- it is NOT a
    revert guard. It guards the OTHER direction: narrowing the new branch's
    gate from `_is_tombstone_log()` to a bare `== "[deleted]"` check, which
    looks like a tightening and is a regression.

    Under that narrowing the `[moved to ...]` case here starts succeeding, and
    a second tombstone lands on top of the first. `move_page()` writes
    `[moved to <dest>]` precisely so that someone arriving from an old link
    can be told where the page went (see the commit that introduced it); a
    `[deleted]` stamped over it destroys the only record of the destination,
    and SimpleRCS has no undo.

    Asserted on the history's BYTES, not on its entry count: a refusal that
    left the `.srcs` rewritten byte-for-different would still have touched a
    file it had no business touching."""
    storage.write_page("notes/m.md", "m body\n", author="mingi", message="first")
    if tombstone_log == "[deleted]":
        storage.delete_page("notes/m.md", author="mingi")
    else:
        storage.move_page("notes/m.md", "notes/elsewhere.md", author="mingi")

    history_path = storage._history_fs_path("notes/m.md")
    before = history_path.read_bytes()
    assert storage.get_history("notes/m.md")[0].message == tombstone_log

    with pytest.raises(PageNotFoundError):
        storage.delete_page("notes/m.md", author="mingi")

    assert history_path.read_bytes() == before, (
        "a refused delete must leave the history file byte-identical -- the signpost this "
        "refusal protects is IN those bytes"
    )
    assert storage.external_changes().changes == [], (
        "a page that left through the front door was never an external change, which is the "
        "same predicate this refusal reads"
    )


def _reappear_right_before_the_tombstone(
    monkeypatch: pytest.MonkeyPatch,
    page_path: Path,
    text: str,
) -> None:
    """The orphaned-history path's counterpart to
    `_save_externally_right_after_the_capture()` above.

    A different seam, because that one hangs off `_capture_out_of_band_content()`
    and this path never calls it. `_refuse_if_hard_linked()` on the history file
    is the last thing to run before the tombstone commit, so injecting there
    lands inside the window the reappearance check exists to cover."""
    real_refuse = LocalFileStorage._refuse_if_hard_linked  # a staticmethod: no `self`
    fired = False

    def refuse_then_reappear(fs_path, rel_path, **kwargs):
        nonlocal fired
        outcome = real_refuse(fs_path, rel_path, **kwargs)
        if not fired and fs_path.suffix == ".srcs":
            fired = True
            page_path.parent.mkdir(parents=True, exist_ok=True)
            page_path.write_text(text, encoding="utf-8")
        return outcome

    monkeypatch.setattr(LocalFileStorage, "_refuse_if_hard_linked", staticmethod(refuse_then_reappear))


def test_delete_page_refuses_when_the_live_file_reappears_before_the_tombstone(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window is the same real I/O the round-51 witness covers on the
    ordinary path -- the SimpleRCS open, `rcs.log()`, the If-Match evaluation,
    the hard-link recheck -- and a file coming back inside it is ordinary: an
    editor's undo, or a sync client replicating the revert of the delete.

    Committing `[deleted]` over it would leave a page that answers `GET` while
    its history says it is gone, and `/external-changes` would then say nothing
    at all about it, because a tombstone at HEAD is how that report recognises
    a page that left through the front door. The refusal keeps the file and the
    history telling the same story.

    The remedy in the message has to name a surface the caller actually has --
    `mcp_server._as_tool_error()` hands this text straight to a model, which
    has `read_page`, not a page to reload (round 52's rule)."""
    storage.write_page("notes/delta.md", "delta\n", author="mingi", message="first")
    page_path = _orphan_a_page_by_deleting_its_file(storage, "notes/delta.md")
    restored = "delta\nand what Obsidian's undo put back\n"
    before = storage._history_fs_path("notes/delta.md").read_bytes()
    _reappear_right_before_the_tombstone(monkeypatch, page_path, restored)

    with pytest.raises(LiveFileChangedError) as caught:
        storage.delete_page("notes/delta.md", author="mingi")

    assert page_path.read_text(encoding="utf-8") == restored, "the file that came back must survive"
    assert storage._history_fs_path("notes/delta.md").read_bytes() == before, (
        "nothing was committed -- this refusal fires before the tombstone, unlike the unlink-time "
        "one on the ordinary path, where the commit is already durable"
    )
    message = str(caught.value)
    assert "reappeared" in message
    assert "nothing " in message and "was changed" in message
    assert "read_page" in message, "the remedy must name a surface an MCP agent actually has"

    monkeypatch.undo()
    # And the ordinary state is reachable again: the page is simply there.
    assert storage.read_page("notes/delta.md").content == restored


def test_the_external_change_report_and_delete_page_read_one_tombstone_predicate(
    storage: LocalFileStorage,
) -> None:
    """Scoped to paths with NO LIVE FILE, and stated in terms of whether the
    procedure SUCCEEDS. Both halves of that scoping are needed, and each has a
    counterexample that makes the unbounded both-directions claim false:

    - an ordinary live page is absent from the report and `delete_page()`
      succeeds on it, so "in the report iff deletable" fails immediately;
    - an orphan whose history cannot be read is IN the report (as `unclear`,
      which is the report refusing to guess) while `delete_page()` raises, so
      even restricted to missing files the two do not agree on every path --
      they agree on the tombstone question, which is the one thing they are
      being asked to share.

    What is pinned is that `_is_tombstone_log()` stays ONE predicate. It is
    now load-bearing on a write path as well as on the report's, and two
    copies of a rule like this drift into a report that lists a path the
    delete refuses -- the exact dead end round 56 closed."""
    storage.write_page("live.md", "still here\n", author="mingi", message="first")
    storage.write_page("orphaned.md", "gone from disk\n", author="mingi", message="first")
    storage.write_page("soft-deleted.md", "removed properly\n", author="mingi", message="first")
    storage.write_page("moved.md", "moved properly\n", author="mingi", message="first")
    _orphan_a_page_by_deleting_its_file(storage, "orphaned.md")
    storage.delete_page("soft-deleted.md", author="mingi")
    storage.move_page("moved.md", "moved-to.md", author="mingi")

    no_live_file = ["orphaned.md", "soft-deleted.md", "moved.md"]
    for path in no_live_file:
        assert not storage.page_exists(path), f"{path} must have no live file for this claim to apply"

    reported = {c.path for c in storage.external_changes().changes}

    for path in no_live_file:
        try:
            storage.delete_page(path, author="mingi")
        except PageNotFoundError:
            deletable = False
        else:
            deletable = True
        assert deletable == (path in reported), (
            f"{path}: the report and delete_page disagree about whether this history has been "
            f"accounted for (reported={path in reported}, deletable={deletable}) -- they read "
            "the same `_is_tombstone_log` predicate and must not drift apart"
        )

    assert "live.md" not in reported, "the counterexample the claim is scoped away from"
    storage.delete_page("live.md", author="mingi")


def test_an_externally_renamed_page_is_repaired_by_renaming_it_back_and_then_moving_it(
    storage: LocalFileStorage,
) -> None:
    """The `renamed` procedure, pinned as the documented one (SPEC section 9.8).

    No `adopt=True` on `move_page()` was added for this, deliberately: this
    sequence reaches the same end state, and the only thing an adopt flag would
    additionally buy is deleting a `.srcs` from inside the API -- something
    this codebase does nowhere, and which `DestinationExistsError`'s own
    message calls out as destroying a page's past.

    The first step happens OUTSIDE the wiki, which is not a wart: it is the
    same surface the rename happened on. `move_page()` needs a live file at the
    source, so the file has to be where the history says it is before the
    history can be told to follow it."""
    storage.write_page("notes/beta.md", "beta body\n", author="mingi", message="first")
    storage.write_page("index.md", "see [[notes/beta]] for details\n", author="mingi", message="link")
    page_path = storage._page_fs_path("notes/beta.md")
    renamed_to = storage._page_fs_path("notes/beta-new.md")
    page_path.rename(renamed_to)

    reported = storage.external_changes().changes
    assert [(c.path, c.verdict, c.moved_to) for c in reported] == [("notes/beta.md", "renamed", "notes/beta-new.md")]

    # Step 1, outside the wiki. Step 2, through it.
    renamed_to.rename(page_path)
    storage.move_page("notes/beta.md", "notes/beta-new.md", author="mingi", rewrite_links=True)

    assert storage.get_history("notes/beta.md")[0].message == "[moved to notes/beta-new.md]", (
        "the old path keeps the signpost, so an old link still has an answer"
    )
    assert [e.message for e in storage.get_history("notes/beta-new.md")] == ["first"], (
        "the history followed the page rather than starting over"
    )
    # Asserted through the link graph rather than on the rewritten text: the
    # rewriter emits the shortest unambiguous target (`[[beta-new]]` here, not
    # `[[notes/beta-new]]`), and what matters is where the link lands.
    assert storage.get_backlinks("notes/beta-new.md") == ["index.md"], (
        "the backlinks the external rename broke are repaired -- check-links reported this "
        "perfectly intact corpus as broken"
    )
    assert storage.get_backlinks("notes/beta.md") == [], "nothing still points at the dead name"
    assert storage.external_changes().changes == []


def test_the_same_procedure_repairs_a_rename_whose_verdict_has_degraded_to_deleted(
    storage: LocalFileStorage,
) -> None:
    """One further edit after the rename breaks byte-identity, and the report
    honestly downgrades `renamed` to `deleted` -- it will not claim a rename it
    cannot see evidence for.

    The point of this test is that the DEGRADATION IS IN THE GUESS ONLY. What
    is lost is the report's `moved_to`, not recoverability: a person who knows
    where the file went runs the identical procedure, the history continues
    across the edit rather than restarting, and the external edit is captured
    as its own version rather than being backdated into the old one."""
    storage.write_page("notes/delta.md", "delta body\n", author="mingi", message="first")
    page_path = storage._page_fs_path("notes/delta.md")
    renamed_to = storage._page_fs_path("notes/delta-new.md")
    page_path.rename(renamed_to)
    renamed_to.write_text("delta body\nand one more line\n", encoding="utf-8")

    reported = storage.external_changes().changes
    assert [(c.path, c.verdict, c.moved_to) for c in reported] == [("notes/delta.md", "deleted", None)], (
        "the report degrades to `deleted` -- a rename plus an edit is not something content equality can still see"
    )

    renamed_to.rename(page_path)
    storage.move_page("notes/delta.md", "notes/delta-new.md", author="mingi")

    assert [e.message for e in storage.get_history("notes/delta-new.md")] == ["[external edit]", "first"], (
        "history is continuous across the external edit rather than starting over"
    )
    assert storage.read_page("notes/delta-new.md").content == "delta body\nand one more line\n"
    assert storage.get_history("notes/delta.md")[0].message == "[moved to notes/delta-new.md]"
    assert storage.external_changes().changes == []


def test_move_page_refuses_an_externally_renamed_destination_that_was_already_captured(
    storage: LocalFileStorage,
) -> None:
    """The cost of waiting: once `reconcile()` has run, the destination has a
    history of its own and `move_page()` will not move onto it.

    This is the guard working, not a defect -- a destination holding a history
    is a page whose past would be destroyed to make room, and refusing is the
    same rule that protects a soft-deleted page's `.srcs`. The way out is to
    remove that one duplicate history by hand, OUTSIDE the API, which is why
    no `adopt=True` was added: nothing in this API deletes a `.srcs`.

    The refusal must be the history-flavoured one. A destination with a live
    file gets the same exception with `occupied_by_history=False` and a
    different sentence ("pick another name"), which would send the reader the
    wrong way entirely."""
    storage.write_page("notes/gamma.md", "gamma body\n", author="mingi", message="first")
    page_path = storage._page_fs_path("notes/gamma.md")
    renamed_to = storage._page_fs_path("notes/gamma-new.md")
    page_path.rename(renamed_to)
    storage.reconcile()
    assert [e.message for e in storage.get_history("notes/gamma-new.md")] == ["[external edit]"]

    renamed_to.rename(page_path)
    destination_history = storage._history_fs_path("notes/gamma-new.md")
    before = destination_history.read_bytes()

    with pytest.raises(DestinationExistsError) as caught:
        storage.move_page("notes/gamma.md", "notes/gamma-new.md", author="mingi")

    assert caught.value.occupied_by_history, (
        "the reader has to be told the name is held by a HISTORY, not by a page -- 'pick another "
        "name' is the wrong advice here"
    )
    assert destination_history.read_bytes() == before, "a refused move must not touch the history it refused over"

    # Removed by hand, outside the API, exactly as the procedure says.
    destination_history.unlink()
    storage.move_page("notes/gamma.md", "notes/gamma-new.md", author="mingi")

    assert [e.message for e in storage.get_history("notes/gamma-new.md")] == ["first"]
    assert storage.get_history("notes/gamma.md")[0].message == "[moved to notes/gamma-new.md]"
    assert storage.external_changes().changes == []
