"""Copies a git wiki, such as a GitHub Wiki checkout, into a folder with RCS history.

    uv run python scripts/export_rcs.py <git repository> <new folder>

Every file of the last commit is copied. Every page gets an `RCS/<page>,v` with
one revision per commit: its text, author, date, message and, as `commitid`, the
commit's hash. Deleted pages keep their history. The repository is only read.
"""

import argparse
import sys
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from moziwiki.config import Settings
from moziwiki.storage.exceptions import WikiStorageError
from moziwiki.storage.git import GitFileStorage, _Commit
from moziwiki.storage.local import _is_page_filename, _is_tombstone_log
from moziwiki.storage.rcs import append_revision


def _pages(git: GitFileStorage) -> list[str]:
    """Every page there is or ever was."""
    paths = {path for commit in git._log() for _status, path in commit.files} | set(git.list_history_paths())
    return sorted(p for p in paths if _is_page_filename(p) and not any(part.startswith(".") for part in p.split("/")))


def _revisions(git: GitFileStorage, path: str, *, is_live: bool) -> list[tuple[_Commit, bytes]]:
    """A page's commits with its text after each, oldest first."""

    # shortcut: one git process (about 5 ms) per revision; use `cat-file --batch` if an export takes too long.
    def blob(commit: str, name: str) -> bytes:
        return git._git("cat-file", "blob", f"{commit}:{name}").encode("utf-8", errors="surrogateescape")

    revisions = []
    for commit in reversed(git._page_log(path)):
        status, name = commit.files[0]
        revisions.append((commit, b"" if status == "D" else blob(commit.sha, name)))
    text = blob("HEAD", path) if is_live else b""
    if not revisions or text != revisions[-1][1]:
        # Settled in a merge, which the page's own log leaves out. The commit that decided it goes
        # last: the merge itself, or an earlier one whose side the merge took. A page that never
        # reached the main line has only the merge that dropped it.
        merges = ("--first-parent", "-m"), ("--full-history", "-m")
        last = next(found[0] for flags in merges if (found := git._log("--max-count=1", *flags, "--", path)))
        revisions = [(commit, was) for commit, was in revisions if commit.sha != last.sha] + [(last, text)]
    return revisions


@dataclass(frozen=True)
class Revision:
    sha: str
    author: str
    date: datetime
    message: str
    text: bytes


def copy_wiki(source: Path, target: Path, history_dir: str) -> Iterator[tuple[str, list[Revision]]]:
    """Copies the files of the last commit, then yields every page with its revisions, oldest first."""
    git = GitFileStorage(source.resolve())
    git.check_usable()
    if target.exists() and any(target.iterdir()):
        raise ValueError(f"{target} is not empty")
    tracked = git._git("ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0")
    pages = _pages(git)
    if reserved := [path for path in (*tracked, *pages) if history_dir in path.split("/")]:
        raise ValueError(f"{reserved[0]}: a folder named {history_dir} would mix with the page history")

    target.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as directory:
        # A second index, so the repository's own stays as it is.
        index = {"GIT_INDEX_FILE": str(Path(directory, "index"))}
        git._git("read-tree", "HEAD", env=index)
        git._git("-c", "core.autocrlf=false", "checkout-index", "--all", f"--prefix={target.resolve()}/", env=index)

    # `_Commit` has only the first line of a message.
    records = git._git("log", "--format=%H%x00%B%x01").split("\x01\n")
    messages = dict(record.split("\0") for record in records if record)
    live = set(git.list_history_paths())
    for path in pages:
        revisions = [
            Revision(
                commit.sha,
                commit.author,
                datetime.fromisoformat(commit.date).astimezone(),
                messages[commit.sha].strip(),
                text,
            )
            for commit, text in _revisions(git, path, is_live=path in live)
        ]
        if path not in live and not _is_tombstone_log(revisions[-1].message):
            revisions[-1] = replace(revisions[-1], message="[deleted]")  # how the wiki knows it was on purpose
        yield path, revisions


def export(source: Path, target: Path, rcs_dir: str = "RCS") -> tuple[int, int]:
    """Returns how many pages and revisions were written."""
    pages = total = 0
    for path, revisions in copy_wiki(source, target, rcs_dir):
        data = b""
        for revision in revisions:
            data = append_revision(
                data,
                revision.text,
                author=revision.author,
                log=revision.message,
                date=revision.date,
                commitid=revision.sha,
            )
        history = target / Path(path).parent / rcs_dir / f"{Path(path).name},v"
        history.parent.mkdir(parents=True, exist_ok=True)
        history.write_bytes(data)
        history.chmod(0o444)
        pages += 1
        total += len(revisions)
    return pages, total


def run_command(parser: argparse.ArgumentParser, export: Callable[[argparse.Namespace], tuple[int, int]]) -> int:
    parser.add_argument("source", type=Path, help="git repository of the wiki; it is only read")
    parser.add_argument("target", type=Path, help="folder to create")
    args = parser.parse_args()
    try:
        pages, revisions = export(args)
    except (ValueError, OSError, WikiStorageError) as exc:
        sys.stderr.write(f"{parser.prog}: {exc}\n")
        return 1
    sys.stdout.write(f"{pages} pages, {revisions} revisions -> {args.target}\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--rcs-dir", default="RCS", help="name of the history folders, as in WIKI_RCS_DIR")
    return run_command(
        parser,
        lambda args: export(args.source, args.target, Settings._rcs_dir_must_be_one_folder_name(args.rcs_dir)),
    )


if __name__ == "__main__":
    sys.exit(main())
