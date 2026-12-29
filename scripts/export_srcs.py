"""Copies a git wiki, such as a GitHub Wiki checkout, into a folder with SimpleRCS history.

    uv run python scripts/export_srcs.py <git repository> <new folder>

Every file of the last commit is copied. Every page gets a `.srcs/<page>.srcs`
with one version per commit: its text, author, date and message. Deleted pages
keep their history. The repository is only read.
"""

import argparse
import sys
from pathlib import Path

from simple_rcs.simple_rcs import SimpleRCS, SimpleRCSCorruptionError

from export_rcs import Revision, copy_wiki, run_command
from moziwiki.storage.local import _HISTORY_SUFFIX, _for_simple_rcs

_HISTORY_DIR = ".srcs"


def _history(revisions: list[Revision]) -> bytes | None:
    """A `.srcs` file, or None where SimpleRCS would not give back every version of the page."""
    rcs = SimpleRCS()  # in memory: on disk every commit would be synced on its own
    try:
        for revision in revisions:
            rcs.commit(
                _for_simple_rcs(revision.text.decode()),
                author=revision.author,
                log=revision.message,
                # Local time without an offset, as the wiki itself writes it.
                date=revision.date.replace(tzinfo=None).isoformat(),
            )
        data = rcs.get_bytes()
        stored = SimpleRCS(data)
        # `verify()` rebuilds every version it finds and compares its hash.
        return data if len(stored.log()) == len(revisions) and stored.verify() else None
    except (SimpleRCSCorruptionError, UnicodeDecodeError):
        return None


def export(source: Path, target: Path) -> tuple[int, int]:
    """Returns how many pages and versions were written."""
    pages = total = 0
    for path, revisions in copy_wiki(source, target, _HISTORY_DIR):
        data = _history(revisions)
        if data is None:
            raise ValueError(f"{path}: SimpleRCS cannot store this history without errors; export_rcs.py can")
        history = target / _HISTORY_DIR / f"{path}{_HISTORY_SUFFIX}"
        history.parent.mkdir(parents=True, exist_ok=True)
        history.write_bytes(data)
        pages += 1
        total += len(revisions)
    return pages, total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    return run_command(parser, lambda args: export(args.source, args.target))


if __name__ == "__main__":
    sys.exit(main())
