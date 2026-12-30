"""`GitFileStorage`: the same directory of `.md` files, versioned by git.

For a wiki that already is a git repository, such as a GitHub Wiki checkout.
Everything that only looks at files (links, search, graph, attachments, path
checks) is inherited; this module replaces the parts that read or write history.

A page's version is the hash of the last commit that touched it. An ordinal
would read better, but it changes when a pull brings in an earlier commit, and
`If-Match` would then accept a stale edit.

Commits stay local. Pulling and pushing belong to whoever runs the wiki.
"""

import contextlib
import difflib
import logging
import os
import re
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from moziwiki.storage.base import (
    Diff,
    HistoryEntry,
    MoveResult,
    PageContent,
    PageInfo,
    ReconcileFailure,
    ReconcileReport,
)
from moziwiki.storage.exceptions import (
    DestinationExistsError,
    InvalidPagePathError,
    LiveFileChangedError,
    PageConflictError,
    PageEncodingError,
    PageNotFoundError,
    PreconditionRequiredError,
    StorageAccessError,
    StorageMisconfiguredError,
    VersionNotFoundError,
    WikiStorageError,
)
from moziwiki.storage.local import (
    _CAPTURE_AUTHOR,
    _CAPTURE_LOG,
    LocalFileStorage,
    _bytes_digest,
    _if_match_satisfied,
    _if_none_match_satisfied,
    _is_page_filename,
    _live_file_unchanged,
    _LiveFileWitness,
    _mode,
    _normalized_expected_version,
    _without_cr,
)

logger = logging.getLogger(__name__)

_GIT_TIMEOUT_SECONDS = 60
_VERSION_LENGTH = 12
#: `X-Wiki-Author: Name <mail>` sets both halves of the git author.
_AUTHOR_RE = re.compile(r"^(?P<name>[^<>]+) <(?P<email>[^<>\s]+)>$")
#: What git strips from the ends of a name; a name of nothing else is an error.
_IDENT_CRUD = " .,:;<>\"\\'"
#: Record separator, then hash, author, date, subject. File names follow, NUL-separated.
_LOG_FORMAT = "--format=%x01%H%x1f%an%x1f%ad%x1f%s"


@dataclass(frozen=True)
class _Commit:
    sha: str
    author: str
    date: str
    message: str
    #: `(status, path)`; a rename is `("R", new path)`.
    files: list[tuple[str, str]]

    @property
    def version(self) -> str:
        return self.sha[:_VERSION_LENGTH]


def _parse_log(output: str) -> list[_Commit]:
    commits = []
    for record in output.split("\x01")[1:]:
        header, *fields = record.split("\0")
        sha, author, date, message = header.split("\x1f", 3)
        files = []
        names = iter(field.lstrip("\n") if i == 0 else field for i, field in enumerate(fields))
        for status in names:
            if not status:
                continue
            if status[0] in "RC":
                next(names)
            files.append((status[0], next(names)))
        commits.append(_Commit(sha, author, date, message, files))
    return commits


def is_git_root(root: Path) -> bool:
    return _mode(root / ".git") != 0


class GitFileStorage(LocalFileStorage):
    def __init__(self, root: Path | str, history_dirname: str = ".srcs") -> None:
        super().__init__(root, history_dirname)
        # git has one index per repository, so commits to different pages exclude each other too.
        self._commit_lock = threading.Lock()
        self._has_commits = False

    # -- git ---------------------------------------------------------------

    def _git(self, *args: str, stdin: str = "", env: dict[str, str] | None = None, ok: tuple[int, ...] = (0,)) -> str:
        """Runs git in the vault. Raises `StorageAccessError` if it fails."""
        # An inherited GIT_DIR or GIT_INDEX_FILE would aim this at another repository.
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        command = [
            "git",
            # A page may be called `*.md` or `:(top)x.md`; it is a name, never a pattern.
            "--literal-pathspecs",
            # A bind-mounted vault belongs to the host's user, which git refuses by default.
            *("-c", "safe.directory=*"),
            # Nobody is there to type a passphrase.
            *("-c", "commit.gpgsign=false"),
            # A user's settings that would change what `_parse_log()` reads.
            *("-c", "log.showSignature=false", "-c", "log.showRoot=true"),
            *args,
        ]
        try:
            done = subprocess.run(  # noqa: S603 -- no shell; page names only ever follow `--`
                command,
                cwd=self.root,
                input=stdin.encode(),
                capture_output=True,
                timeout=_GIT_TIMEOUT_SECONDS,
                env=clean | {"LC_ALL": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0"} | (env or {}),
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.error("git %s could not run: %s", args[0], exc)
            raise StorageAccessError(str(self.root)) from exc
        if done.returncode not in ok:
            logger.error("git %s failed (%d): %s", args[0], done.returncode, done.stderr.decode(errors="replace"))
            raise StorageAccessError(str(self.root))
        return done.stdout.decode("utf-8", errors="surrogateescape")

    def _is_empty(self) -> bool:
        """A repository with no commit yet, where `git log` is an error."""
        if not self._has_commits:
            self._has_commits = bool(self._git("rev-parse", "--verify", "--quiet", "HEAD", ok=(0, 1)).strip())
        return not self._has_commits

    def _log(self, *args: str) -> list[_Commit]:
        if self._is_empty():
            return []
        date = "--date=format-local:%Y-%m-%dT%H:%M:%S"
        return _parse_log(self._git("log", "-z", "--name-status", "--find-renames", _LOG_FORMAT, date, *args))

    def _head(self, rel_path: str) -> _Commit | None:
        commits = self._log("--max-count=1", "--", rel_path)
        return commits[0] if commits else None

    def _page_log(self, rel_path: str) -> list[_Commit]:
        """Every commit of a page, newest first, following it across renames."""
        return self._log("--follow", "--", rel_path)

    def _commit(self, paths: list[str], *, author: str, message: str) -> None:
        """Commits exactly `paths`, leaving anything else that is staged alone."""
        match = _AUTHOR_RE.match(author)
        name, email = (match["name"], match["email"]) if match else (author, "")
        name = re.sub(r"[<>\n]", "", name).strip(_IDENT_CRUD) or "anonymous"
        # Author and committer are the same person, as in an edit made on GitHub Wiki's own page.
        identity = {f"GIT_{role}_NAME": name for role in ("AUTHOR", "COMMITTER")}
        identity |= {f"GIT_{role}_EMAIL": email for role in ("AUTHOR", "COMMITTER")}
        # `add` would mark a conflicted page as resolved, and the clean-up below would undo a merge's staging.
        merging = self._git("rev-parse", "--verify", "--quiet", "MERGE_HEAD", ok=(0, 1))
        if merging or self._git("ls-files", "--unmerged"):
            logger.error("a merge or rebase is in progress in %s -- finish it before saving pages", self.root)
            raise StorageAccessError(str(self.root))
        self._git("add", "--all", "--force", "--", *paths)
        try:
            self._git("commit", "--quiet", "--only", "--file=-", "--", *paths, stdin=message, env=identity)
        except StorageAccessError:
            with contextlib.suppress(StorageAccessError):
                self._git("reset", "--quiet", "--", *paths)
            raise

    @contextlib.contextmanager
    def _writing(self, *rel_paths: str) -> Iterator[None]:
        with self._locked_for_write_all(*rel_paths), self._commit_lock:
            yield

    def _capture(self, rel_path: str, page_path: Path) -> tuple[bytes, _LiveFileWitness]:
        """Commits an edit made outside the wiki, so the next step cannot lose it.

        Returns the bytes now on disk and a witness of them. The witness is taken
        before the commit: a file saved again in between fails the later check.
        """
        self._refuse_if_hard_linked(page_path, rel_path)
        try:
            raw = page_path.read_bytes()
        except OSError as exc:
            raise StorageAccessError(rel_path) from exc
        if self._git("status", "--porcelain", "--ignored", "--", rel_path):
            self._commit([rel_path], author=_CAPTURE_AUTHOR, message=_CAPTURE_LOG)
        return raw, _LiveFileWitness(True, len(raw), _bytes_digest(raw))

    @staticmethod
    def _restore(page_path: Path, raw: bytes | None) -> None:
        """Undoes a file change whose commit failed."""
        if raw is None:
            page_path.unlink(missing_ok=True)
        else:
            page_path.parent.mkdir(parents=True, exist_ok=True)
            page_path.write_bytes(raw)

    def check_usable(self) -> None:
        self._check_root_is_usable()
        try:
            prefix = self._git("rev-parse", "--show-prefix").strip()
        except StorageAccessError as exc:
            logger.error("WIKI_ENGINE=git, but %s is not a git repository (or git is not installed)", self.root)
            raise StorageMisconfiguredError from exc
        if prefix:
            logger.error("WIKI_ENGINE=git needs WIKI_ROOT to be the top of the repository, not %r", prefix)
            raise StorageMisconfiguredError

    # -- reading -----------------------------------------------------------

    def list_pages(self) -> list[PageInfo]:
        paths = self.list_page_paths()
        latest: dict[str, _Commit] = {}
        for commit in self._log():
            for _status, path in commit.files:
                latest.setdefault(path, commit)
        return [
            PageInfo(path=p, version=c.version, author=c.author, date=c.date, message=c.message)
            if (c := latest.get(p))
            else PageInfo(path=p, version="", author="", date="")
            for p in paths
        ]

    # shortcut: one git process (about 5 ms) per page read, so search() costs that
    # times the page count; read every head with one `git log` if a wiki outgrows it.
    def read_page(self, path: str) -> PageContent:
        rel_path = self._normalize_rel_path(path)
        page_path = self._page_fs_path(rel_path)
        with self._lock_for(rel_path):
            if not self._safe_exists(page_path, rel_path):
                raise PageNotFoundError(rel_path)
            # Before the content: if a pull lands in between, the version is the older
            # one and a save based on this read is refused rather than overwriting.
            head = self._head(rel_path)
            try:
                content = page_path.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                raise PageEncodingError(rel_path, str(exc)) from exc
            except OSError as exc:
                raise StorageAccessError(rel_path) from exc
        return self._page_content(rel_path, content, head)

    @staticmethod
    def _page_content(rel_path: str, content: str, commit: _Commit | None, *, created: bool = False) -> PageContent:
        return PageContent(
            path=rel_path,
            content=content,
            version=commit.version if commit else "",
            author=commit.author if commit else "",
            date=commit.date if commit else "",
            message=commit.message if commit else "",
            created=created,
        )

    def get_history(self, path: str, limit: int | None = None) -> list[HistoryEntry]:
        rel_path = self._normalize_rel_path(path)
        commits = self._page_log(rel_path)
        if not commits and not self._safe_exists(self._page_fs_path(rel_path), rel_path):
            raise PageNotFoundError(rel_path)
        return [HistoryEntry(version=c.version, author=c.author, date=c.date, message=c.message) for c in commits][
            :limit
        ]

    def _content_at(self, rel_path: str, commits: list[_Commit], version: str) -> tuple[_Commit, str]:
        # Looked up in the page's own log, so a hash cannot reach another page's text.
        commit = next((c for c in commits if len(version) >= 7 and c.sha.startswith(version)), None)
        if commit is None:
            raise VersionNotFoundError(rel_path, version)
        status, path_then = commit.files[0]
        if status == "D":
            return commit, ""
        return commit, _without_cr(self._git("cat-file", "blob", f"{commit.sha}:{path_then}")).encode(
            "utf-8", errors="surrogateescape"
        ).decode("utf-8", errors="replace")

    def get_version(self, path: str, version: str) -> PageContent:
        rel_path = self._normalize_rel_path(path)
        commits = self._page_log(rel_path)
        if not commits:
            raise PageNotFoundError(rel_path)
        commit, content = self._content_at(rel_path, commits, version)
        return self._page_content(rel_path, content, commit)

    def diff_versions(self, path: str, version_a: str, version_b: str) -> Diff:
        rel_path = self._normalize_rel_path(path)
        commits = self._page_log(rel_path)
        if not commits:
            raise PageNotFoundError(rel_path)
        before, after = (self._content_at(rel_path, commits, v)[1].splitlines() for v in (version_a, version_b))
        lines = difflib.unified_diff(before, after, f"Version {version_a}", f"Version {version_b}", lineterm="")
        return Diff(path=rel_path, diff="".join(f"{line}\n" for line in lines))

    def list_history_paths(self) -> list[str]:
        """Pages in the last commit. `external_changes()` reports those with no file on disk."""
        if self._is_empty():
            return []
        tracked = self._git("ls-tree", "-r", "-z", "--name-only", "HEAD").split("\0")
        return sorted(p for p in tracked if _is_page_filename(p) and not any(s.startswith(".") for s in p.split("/")))

    # -- writing -----------------------------------------------------------

    @staticmethod
    def _check_if_match(rel_path: str, if_match: str | None, current: str | None) -> None:
        if if_match is not None and not _if_match_satisfied(if_match, current):
            raise PageConflictError(
                rel_path, expected_version=_normalized_expected_version(if_match), current_version=current
            )

    def write_page(
        self,
        path: str,
        content: str,
        *,
        author: str,
        message: str = "",
        if_match: str | None = None,
        if_none_match: str | None = None,
        require_precondition: bool = False,
    ) -> PageContent:
        rel_path = self._normalize_rel_path(path)
        page_path = self._page_fs_path(rel_path)
        content = _without_cr(content)
        with self._writing(rel_path):
            self._check_no_directory_collision(rel_path, page_path, caller="write_page")
            exists = self._safe_exists(page_path, rel_path)
            if exists:
                if require_precondition and if_match is None and if_none_match is None:
                    raise PreconditionRequiredError(rel_path)
                head = self._head(rel_path)
                current = head.version if head else ""
            else:
                self._check_no_directory_composition_twin(rel_path, caller="write_page")
                self._check_no_composition_twin(rel_path, page_path, caller="write_page")
                current = None
            self._check_if_match(rel_path, if_match, current)
            if if_none_match is not None and not _if_none_match_satisfied(if_none_match, current):
                raise PageConflictError(rel_path, expected_version=None, current_version=current)

            raw, witness = self._capture(rel_path, page_path) if exists else (None, _LiveFileWitness(False, 0, ""))
            if raw != content.encode():
                try:
                    page_path.parent.mkdir(parents=True, exist_ok=True)
                    self._atomic_write(page_path, content, rel_path, witness=witness)
                except OSError as exc:
                    logger.error("write_page: could not write %r: %s", rel_path, exc)
                    raise InvalidPagePathError(rel_path, "filesystem rejected this path (see server logs)") from exc
                try:
                    # GitHub Wiki's own wording for a save without a message.
                    default = f"{'Updated' if exists else 'Created'} {page_path.stem}"
                    self._commit([rel_path], author=author, message=message.strip() or default)
                except StorageAccessError:
                    self._restore(page_path, raw)
                    raise
            return self._page_content(rel_path, content, self._head(rel_path), created=not exists)

    def delete_page(
        self,
        path: str,
        *,
        author: str,
        if_match: str | None = None,
        require_precondition: bool = False,
    ) -> None:
        rel_path = self._normalize_rel_path(path)
        page_path = self._page_fs_path(rel_path)
        with self._writing(rel_path):
            exists = self._safe_exists(page_path, rel_path)
            if exists and require_precondition and if_match is None:
                raise PreconditionRequiredError(rel_path, operation="delete")
            head = self._head(rel_path)
            self._check_if_match(rel_path, if_match, (head.version if head else "") if exists else None)
            if not exists and rel_path not in self.list_history_paths():
                raise PageNotFoundError(rel_path)
            raw = None
            if exists:
                raw, witness = self._capture(rel_path, page_path)
                self._refuse_if_saved_meanwhile(rel_path, page_path, witness)
                self._unlink(rel_path, page_path)
            try:
                self._commit([rel_path], author=author, message="[deleted]")
            except StorageAccessError:
                if raw is not None:
                    self._restore(page_path, raw)
                raise
            self._remove_empty_ancestor_directories(page_path.parent)

    @staticmethod
    def _refuse_if_saved_meanwhile(rel_path: str, page_path: Path, witness: _LiveFileWitness) -> None:
        if not _live_file_unchanged(page_path, witness):
            raise LiveFileChangedError(rel_path, "another program saved this page just now -- re-read it and retry")

    @staticmethod
    def _unlink(rel_path: str, page_path: Path) -> None:
        try:
            page_path.unlink(missing_ok=True)
        except OSError as exc:
            logger.error("delete_page: could not remove %r: %s", rel_path, exc)
            raise InvalidPagePathError(rel_path, "filesystem rejected this path (see server logs)") from exc

    def move_page(
        self,
        path: str,
        new_path: str,
        *,
        author: str,
        if_match: str | None = None,
        rewrite_links: bool = False,
    ) -> MoveResult:
        """One commit removes the old path and adds the new one, which is what
        `git log --follow` needs to carry the history over.

        A path that held a page deleted earlier is a valid destination here:
        its commits stay in the repository.
        """
        source, dest = self._normalize_rel_path(path), self._normalize_rel_path(new_path)
        if source == dest:
            raise InvalidPagePathError(new_path, "a page cannot be moved onto itself")
        # Before the move: afterwards no link resolves to the old name any more.
        backlinks = self.get_backlinks(source)
        source_page, dest_page = self._page_fs_path(source), self._page_fs_path(dest)
        with self._writing(source, dest):
            self._check_no_directory_collision(dest, dest_page, caller="move_page")
            if not self._safe_exists(source_page, source):
                raise PageNotFoundError(source)
            if self._safe_exists(dest_page, dest):
                raise DestinationExistsError(dest)
            self._check_no_directory_composition_twin(dest, caller="move_page", operation="move")
            self._check_no_composition_twin(dest, dest_page, caller="move_page", operation="move", allow=source)
            head = self._head(source)
            self._check_if_match(source, if_match, head.version if head else "")
            _raw, witness = self._capture(source, source_page)
            self._refuse_if_saved_meanwhile(source, source_page, witness)
            try:
                dest_page.parent.mkdir(parents=True, exist_ok=True)
                source_page.rename(dest_page)
            except OSError as exc:
                logger.error("move_page: could not rename %r to %r: %s", source, dest, exc)
                raise InvalidPagePathError(dest, "filesystem rejected this path (see server logs)") from exc
            try:
                self._commit([source, dest], author=author, message=f"[moved to {dest}]")
            except StorageAccessError:
                dest_page.rename(source_page)
                raise
            self._remove_empty_ancestor_directories(source_page.parent)
            moved = self._head(dest)
        version = moved.version if moved else ""
        return MoveResult(
            path=dest,
            old_path=source,
            version=version,
            tombstone_version=version,
            backlinks=backlinks,
            rewritten=self._rewrite_backlinks(backlinks, source, dest, author=author) if rewrite_links else [],
        )

    def reconcile(self) -> ReconcileReport:
        captured: list[PageInfo] = []
        failed: list[ReconcileFailure] = []
        paths = self.list_page_paths()
        for path in paths:
            page_path = self._page_fs_path(path)
            try:
                with self._writing(path):
                    if not self._safe_exists(page_path, path):
                        continue
                    before = self._head(path)
                    self._capture(path, page_path)
                    after = self._head(path)
            except WikiStorageError as exc:
                failed.append(ReconcileFailure(path=path, reason=str(exc)))
                continue
            if after and after != before:
                captured.append(PageInfo(path, after.version, after.author, after.date, after.message))
        return ReconcileReport(scanned=len(paths), captured=captured, skipped=[], failed=failed)

    def store_asset(self, filename: str, data: bytes, *, author: str = "anonymous") -> str:
        """Committed like a page: a push without the image would leave it broken."""
        rel_path = super().store_asset(filename, data)
        with self._writing(rel_path):
            try:
                self._commit([rel_path], author=author, message=f"Uploaded {Path(rel_path).name}")
            except StorageAccessError:
                self._restore(self._page_fs_path(rel_path), None)
                raise
        return rel_path
