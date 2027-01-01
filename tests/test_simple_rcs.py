"""What `storage/local.py` needs from `simple_rcs`, asserted against the raw dependency.

Every defect below shipped in a release this project once used. None raises: the
wrong text simply comes back. See docs/SPEC.md section 10.
"""

from itertools import pairwise
from pathlib import Path

import pytest
from simple_rcs.simple_rcs import SimpleRCS


def _commit_all(path: Path, versions: list[str]) -> list[str]:
    """Commits each version through its own handle, then reads all of them back."""
    for content in versions:
        rcs = SimpleRCS(str(path))
        rcs.commit(content, author="whoever @admin", log="version @2")
        rcs.stream.close()

    rcs = SimpleRCS(str(path))
    try:
        return [rcs.checkout(f"1.{index}") for index in range(len(versions))]
    finally:
        rcs.stream.close()


@pytest.mark.parametrize(
    "line",
    ["Reach out to whoever @admin is on call.", "the last word is ver ", "ver @1.0@;", "@;"],
)
def test_text_that_looks_like_a_block_header_round_trips(tmp_path: Path, line: str) -> None:
    """Fixed in 0.2.0: `ver @` inside a field was taken for the start of a block."""
    versions = [f"intro\n{line}\ntail\n", "intro\nedited\ntail\n", f"intro\n{line}\n"]
    assert _commit_all(tmp_path / "a.srcs", versions) == versions


@pytest.mark.parametrize("separator", ["\x0b", "\x0c", "\x1c", "\x85", "\u2028"])
def test_a_line_separator_inside_a_line_round_trips(tmp_path: Path, separator: str) -> None:
    """Fixed in 0.2.7: reading a delta broke lines where writing it had not."""
    versions = [f"a{separator}b\nc\n", f"a{separator}B\nc\n", f"new\na{separator}B\n"]
    assert _commit_all(tmp_path / "a.srcs", versions) == versions


def test_older_versions_keep_blank_and_repeated_lines(tmp_path: Path) -> None:
    """Fixed in 0.2.5: a delta lost its last blank line and reordered inserts
    made at the same line, so an ordinary edit changed what an older version
    read as."""
    versions = ["\n", "a\n", "b\na\n\n\n", "a\na\n", "\n\na\nb\n\n", "b\n"]
    assert all(older != newer for older, newer in pairwise(versions))
    assert _commit_all(tmp_path / "a.srcs", versions) == versions
