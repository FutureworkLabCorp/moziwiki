"""What the pinned `simple_rcs` is pinned FOR, asserted where it is cheap to see.

`pyproject.toml` names one commit of a FORK (FutureworkLabCorp/SimpleRCS), and
that commit is old on purpose: `wiki_api/storage/local.py`'s corruption-defence
layer, and 21 tests across `test_local_storage.py`, `test_pages.py` and
`test_wiki_views.py`, are built around a defect in the build it names. Upstream
has since fixed that defect -- docs/SPEC.md section 10 records the measurement
and what moving the pin would cost.

Nothing here reaches the network. `tools/simplercs_drift.py` is the half that
does, and it is run by hand; this is the half that cannot be forgotten, because
it runs in every suite run. These tests state the PRECONDITION the guards rest
on, so that a moved pin fails in a place whose name says what happened instead
of as 21 assertions elsewhere whose loudest message is `assert 201 == 500`.

None of them asserts that the defect SHOULD exist. They assert that this
repository's guards and its dependency still disagree in the direction the
guards assume -- the moment they agree, the guards are dead weight and the
tests pinning them are asserting a fiction.
"""

import re
import tomllib
from pathlib import Path

import pytest
from simple_rcs.simple_rcs import SimpleRCS

from wiki_api.storage.local import LocalFileStorage

REPO = Path(__file__).resolve().parent.parent

#: The narrowest known trigger of the false positive: SimpleRCS locates its
#: HEAD block by scanning raw bytes for the literal marker `ver @`, and `@` is
#: stored escaped as `@@` -- so a word ending in "...ver" followed by an
#: "@mention" matches INSIDE the content field. Deliberately ordinary prose;
#: the same sentence `test_local_storage.py` and `test_pages.py` already use
#: for this defect.
_TRIGGER = "Reach out to whoever @admin is on call this week.\n"

#: A git commit ref at the end of a PEP 508 requirement, matched explicitly
#: rather than by splitting on the last "@": the requirement can stop being a
#: git pin at all (`simple_rcs>=0.2.6`, once the source moves to PyPI), and
#: that is a different event from a drifted lockfile. `tools/simplercs_drift.py`
#: matches the same shape the same way.
_GIT_COMMIT_REF = re.compile(r"@(?P<rev>[0-9a-fA-F]{40})\s*$")

#: A PEP 508 requirement's project name: everything before extras, a version
#: specifier, an `@ url`, or an environment marker. Parsed rather than matched
#: on the whole string because `simple_rcs @ git+...`, `simple-rcs`,
#: `simple_rcs[extra]` and `simple_rcs>=0.2.6` are all the same project -- and
#: the last of those is precisely the shape that appears when the pin's SOURCE
#: moves to PyPI. Recognising it as "not simple_rcs at all" would report that
#: event as "the dependency is gone", which is a different and wronger thing.
_REQUIREMENT_NAME = re.compile(r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)")


def _is_simple_rcs(requirement: str) -> bool:
    """PEP 503 name equality -- `simple_rcs` and `simple-rcs` are one project."""
    found = _REQUIREMENT_NAME.match(requirement)
    return found is not None and re.sub(r"[-_.]+", "-", found["name"]).lower() == "simple-rcs"


def _round_trip(path: Path, content: str) -> str:
    """Commits and reads back through the raw dependency.

    No storage guard is in this path on purpose -- the point is what the
    dependency does BEFORE any guard sees it. `LocalFileStorage._close()` is
    borrowed only to close the handle -- `test_local_storage.py` does the same
    where it builds a `.srcs` file directly -- because SimpleRCS closes its own
    handle in `__del__` and nothing else flushes the commit: without the close,
    both the pinned build and a fixed one hand back `''` and the assertions
    below stop distinguishing anything. Re-implementing the
    `owns_handle`/`closed` dance here would be a second copy of a rule that
    already has one owner.
    """
    rcs = SimpleRCS(str(path))
    try:
        rcs.commit(content, author="alice", log="initial")
    finally:
        LocalFileStorage._close(rcs, path.name)

    rcs = SimpleRCS(str(path))
    try:
        return rcs.checkout()
    finally:
        LocalFileStorage._close(rcs, path.name)


def test_the_pinned_simple_rcs_still_loses_content_the_storage_guards_defend_against(tmp_path: Path) -> None:
    """The precondition every corruption guard in `storage/local.py` rests on.

    Asserts only that the content does not survive -- not which corrupted
    value comes back, which is an implementation detail of the scan this
    defect lives in.

    If this fails, the pin moved and the dependency now round-trips the
    trigger correctly. That is good news, and it is also a day of work:
    docs/SPEC.md section 10 records what has to be re-derived first, and the
    21 tests that assert the pinned behaviour fail alongside this one. Do not
    "fix" this test by weakening it -- the guards it speaks for are what would
    then be unreviewed.
    """
    assert _round_trip(tmp_path / "oncall.md.srcs", _TRIGGER) != _TRIGGER, (
        "the pinned simple_rcs round-trips the HEAD-detection trigger correctly -- "
        "the pin has moved; see docs/SPEC.md section 10 before touching anything else."
    )


def test_an_ordinary_at_mention_round_trips_through_the_pinned_simple_rcs(tmp_path: Path) -> None:
    """The other half, so the test above is a claim about ONE shape rather than
    about `@` in general -- a dependency that lost every mention would satisfy
    that assertion while meaning something entirely different. Mirrors the
    pairing `test_local_storage.py` already makes one layer up, between
    `test_write_page_content_that_triggers_simplercs_head_detection_bug_raises_storage_corruption`
    and `test_write_page_with_ordinary_at_mention_content_is_unaffected`.
    """
    ordinary = "Reach out to @admin for help.\n"
    assert _round_trip(tmp_path / "team.md.srcs", ordinary) == ordinary


def test_pyproject_and_uv_lock_name_the_same_simple_rcs_commit() -> None:
    """The pin only means something if there is one of it.

    `uv sync` installs what `uv.lock` says; a reader auditing the dependency
    reads `pyproject.toml`. Two files, one edited by hand and one by tool, and
    the tests above cannot tell a drifted lock from a deliberate bump -- they
    would just fail, blaming the pin the reader can see. A property, not a
    literal: whatever the commit is, both files name it.
    """
    declared = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    spec = next(
        (requirement for requirement in declared["project"]["dependencies"] if _is_simple_rcs(requirement)),
        None,
    )
    if spec is None:
        pytest.fail("simple_rcs is no longer in pyproject.toml's dependencies -- see docs/SPEC.md section 10")

    found = _GIT_COMMIT_REF.search(spec)
    if found is None:
        pytest.fail(
            f"simple_rcs is no longer pinned to a git commit ({spec!r}) -- the source moved. "
            "docs/SPEC.md section 10 assumes a fork commit throughout, and so does "
            "tools/simplercs_drift.py; both have to be re-derived, and so does this test.",
        )
    pin = found["rev"]

    # The bare sha, not `rev=<sha>`: uv normalises a tag ref to `?tag=...#<sha>`
    # and a branch ref to `?branch=...#<sha>`, so only the sha itself survives
    # every shape the source line can take.
    lock = (REPO / "uv.lock").read_text(encoding="utf-8")
    assert pin in lock, (
        f"pyproject.toml pins simple_rcs at {pin}, and uv.lock does not name that commit anywhere -- "
        "`uv sync` and the declared dependency install different builds. See docs/SPEC.md section 10."
    )
