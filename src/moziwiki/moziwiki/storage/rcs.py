"""`RcsFileStorage`: the same directory of `.md` files, versioned by RCS.

`foo/bar.md` keeps its history in `foo/RCS/bar.md,v`, where the RCS commands
look for it, so `rlog foo/bar.md` or `rcsdiff foo/bar.md` works in the vault.
`WIKI_RCS_DIR` gives the folder another name.

Two engines write the same files. `RcsLite` is pure Python and needs nothing
installed; `GnuRcs` leaves saving and checking out to the `ci` and `co` commands.
Both offer the few methods `LocalFileStorage` calls on a `SimpleRCS` object, so
locking, preconditions and the capture of outside edits are all inherited.
"""

import contextlib
import difflib
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from simple_rcs.simple_rcs import SimpleRCS, SimpleRCSCorruptionError

from moziwiki.storage.exceptions import InvalidPagePathError, StorageAccessError, StorageMisconfiguredError
from moziwiki.storage.local import (
    LocalFileStorage,
    _for_simple_rcs,
    _is_page_filename,
    _walk_tree,
)

logger = logging.getLogger(__name__)

_SUFFIX = ",v"
_COMMAND_TIMEOUT_SECONDS = 60

# -- the file format, rcsfile(5) -------------------------------------------

#: A string (`@` doubled inside), a separator, or a word.
_TOKEN = re.compile(rb"\s*(?:(@(?:[^@]++|@@)*+@)|([;:])|([^\s;:@]++))")
_ONLY_SPACE_LEFT = re.compile(rb"\s*\Z")
_DESC = re.compile(rb"\ndesc\s")
_EDIT = re.compile(rb"([ad])(\d+) (\d+)\n?")
#: `expand @o@` stops `co` from rewriting `$Id$` and the like in a page's text.
_EMPTY_FILE = b"head\t;\naccess;\nsymbols;\nlocks; strict;\ncomment\t@# @;\nexpand\t@o@;\n\n\n\ndesc\n@@\n"
#: What GNU RCS stores when no message is given.
_NO_LOG = "*** empty log message ***"
#: An author every RCS release accepts. Anything else goes into the log.
_RCS_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_.+-]*")
#: MoniWiki's log line: address, user, comment.
_LOG_WITH_AUTHOR = re.compile(r"([^;\n]*);;([^\n]*?);;(.*)", re.DOTALL)


@dataclass(frozen=True)
class _Revision:
    num: str
    date: datetime
    author: str
    #: Where the two strings are, `@` signs included.
    log: slice
    text: slice


@dataclass(frozen=True)
class _RcsFile:
    head: slice
    locks: slice
    first_delta: int
    first_deltatext: int
    #: The trunk, newest first. Branches are left alone and not read.
    trunk: list[_Revision]


def _parse_date(raw: bytes) -> datetime:
    year, month, day, hour, minute, second = (int(part) for part in raw.split(b"."))
    # Two digits for the 1900s; second 60 is a leap second.
    return datetime(year + 1900 if year < 100 else year, month, day, hour, minute, min(second, 59), tzinfo=UTC)


class _Tokens:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def take(self) -> slice:
        match = _TOKEN.match(self.data, self.pos)
        if match is None:
            raise SimpleRCSCorruptionError(f"RCS file breaks off at byte {self.pos} of {len(self.data)}")
        self.pos = match.end()
        return slice(*match.span(match.lastindex or 0))

    def value(self) -> slice:
        """The rest of a `keyword value;` phrase."""
        start = self.pos
        while self.data[(token := self.take())] != b";":
            pass
        return slice(start, token.start)

    def phrases(self) -> tuple[dict[bytes, slice], slice]:
        """Phrases up to the next revision number or `desc`, and that token."""
        found: dict[bytes, slice] = {}
        while not (word := self.data[(token := self.take())])[:1].isdigit() and word != b"desc":
            found[word] = self.value()
        return found, token

    def deltatext(self) -> tuple[str, tuple[slice, slice]]:
        """A revision number with its log and text."""
        num = self.data[self.take()].decode()
        if self.data[self.take()] != b"log":
            raise SimpleRCSCorruptionError(f"RCS file has no log for revision {num[:20]!r}")
        log = self.take()
        while self.data[self.take()] != b"text":
            self.value()
        return num, (log, self.take())


def _parse(data: bytes, *, head_only: bool = False) -> _RcsFile:
    """Raises `SimpleRCSCorruptionError` for a file that breaks off or does not add up.

    `head_only` stops after the newest revision, for a listing.
    """
    try:
        return _parse_tokens(data, head_only=head_only)
    except SimpleRCSCorruptionError:
        raise
    except (KeyError, ValueError) as exc:
        raise SimpleRCSCorruptionError(f"not a readable RCS file: {exc!r}") from exc


def _parse_tokens(data: bytes, *, head_only: bool) -> _RcsFile:
    tokens = _Tokens(data)
    admin, token = tokens.phrases()
    first_delta = token.start
    deltas: dict[str, dict[bytes, slice]] = {}
    while data[token] != b"desc":
        num = data[token].decode()
        deltas[num], token = tokens.phrases()
        desc = _DESC.search(data, token.start) if head_only and len(deltas) == 1 else None
        if desc and b"@" not in data[token.start : desc.start()]:  # not inside a string
            tokens.pos = desc.start()
            token = tokens.take()
    tokens.take()
    first_deltatext = tokens.pos

    texts: dict[str, tuple[slice, slice]] = {}
    while not _ONLY_SPACE_LEFT.match(data, tokens.pos) and not (head_only and texts):
        num, strings = tokens.deltatext()
        texts[num] = strings

    trunk: list[_Revision] = []
    num = data[admin[b"head"]].strip().decode()
    while num and not (head_only and trunk):
        delta = deltas.pop(num)  # popped, so a chain that loops raises
        author = data[delta[b"author"]].strip().decode()
        trunk.append(_Revision(num, _parse_date(data[delta[b"date"]]), author, *texts[num]))
        num = data[delta[b"next"]].strip().decode()
    return _RcsFile(admin[b"head"], admin[b"locks"], first_delta, first_deltatext, trunk)


def _quoted(value: bytes) -> bytes:
    return b"@" + value.replace(b"@", b"@@") + b"@"


def _unquoted(token: bytes) -> bytes:
    if token[:1] != b"@":
        raise SimpleRCSCorruptionError(f"RCS file has {token[:20]!r} where a string belongs")
    return token[1:-1].replace(b"@@", b"@")


def _lines(text: bytes) -> list[bytes]:
    # Not `splitlines()`: only LF ends a line in RCS, and a stored `\r` must survive.
    *lines, rest = text.split(b"\n")
    return [line + b"\n" for line in lines] + ([rest] if rest else [])


def _edit_script(source: bytes, target: bytes) -> bytes:
    """`diff -n`: how to turn `source` into `target`."""
    before, after = _lines(source), _lines(target)
    script = b""
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, before, after).get_opcodes():
        if tag in ("replace", "delete"):
            script += b"d%d %d\n" % (i1 + 1, i2 - i1)
        if tag in ("replace", "insert"):
            script += b"a%d %d\n" % (i2, j2 - j1) + b"".join(after[j1:j2])
    return script


def _apply(lines: list[bytes], script: bytes) -> list[bytes]:
    commands = _lines(script)
    result: list[bytes] = []
    done = i = 0
    while i < len(commands):
        match = _EDIT.fullmatch(commands[i])
        if match is None:
            raise SimpleRCSCorruptionError(f"bad RCS edit command {commands[i][:40]!r}")
        line, count = int(match[2]), int(match[3])
        i += 1
        start = line - 1 if match[1] == b"d" else line
        added = commands[i : i + count] if match[1] == b"a" else []
        if not done <= start <= len(lines) or (match[1] == b"d" and start + count > len(lines)):
            raise SimpleRCSCorruptionError(f"RCS edit command {commands[i - 1]!r} does not fit the text")
        result += lines[done:start]
        done = start
        if match[1] == b"d":
            done += count
        elif len(added) != count:
            raise SimpleRCSCorruptionError("RCS edit script breaks off")
        else:
            result += added
            i += count
    return result + lines[done:]


def _next_number(head: str) -> str:
    if not head:
        return "1.1"
    major, minor = head.split(".")
    return f"{major}.{int(minor) + 1}"


def _encode_author(author: str, log: str) -> tuple[str, str]:
    """The `author` field and the log to store.

    RCS allows neither a space nor a Korean letter in an author, so such a name
    goes in front of the message the way MoniWiki writes it.
    """
    log = log.rstrip()
    if _RCS_ID.fullmatch(author) and not _LOG_WITH_AUTHOR.fullmatch(log):
        return author, log or _NO_LOG
    plain = re.sub(r"[^A-Za-z0-9_.+-]+", "_", author).strip("_.+-")
    in_log = re.sub(r";+|\n", ";", author).strip("; ")
    return plain if _RCS_ID.fullmatch(plain) else "wiki", f";;{in_log};;{log}"


def _decode_author(author: str, log: str) -> tuple[str, str]:
    log = log.rstrip("\n")
    if match := _LOG_WITH_AUTHOR.fullmatch(log):
        address, name, log = match.groups()
        author = name.strip() or address.strip() or author
    return author, "" if log == _NO_LOG else log


def append_revision(
    data: bytes, text: bytes, *, author: str, log: str, date: datetime | None = None, commitid: str = ""
) -> bytes:
    """An RCS file with one more revision. `data` is `b""` for a new file.

    Everything else in the file is copied byte for byte, except that a lock is
    released, as `ci -u` does: whoever held it has to look at this revision first.
    """
    data = data or _EMPTY_FILE
    rcs = _parse(data)
    head = rcs.trunk[0] if rcs.trunk else None
    num = _next_number(head.num if head else "")
    date = (date or datetime.now(UTC)).astimezone(UTC)
    if head:
        date = max(date, head.date)  # GNU `ci` refuses to go back in time
    author, log = _encode_author(author, log)
    delta = (
        f"{num}\ndate\t{date:%Y.%m.%d.%H.%M.%S};\tauthor {author};\tstate Exp;\n"
        f"branches;\nnext\t{head.num if head else ''};\n" + (f"commitid\t{commitid};\n" if commitid else "") + "\n"
    )
    parts = [
        data[: rcs.head.start] + b"\t" + num.encode(),
        data[rcs.head.stop : rcs.locks.start],
        data[rcs.locks.stop : rcs.first_delta] + delta.encode(),
        data[rcs.first_delta : rcs.first_deltatext],
        b"\n\n\n%s\nlog\n%s\ntext\n%s" % (num.encode(), _quoted(f"{log}\n".encode()), _quoted(text)),
    ]
    if head:
        script = _edit_script(text, _unquoted(data[head.text]))
        parts += [data[rcs.first_deltatext : head.text.start], _quoted(script), data[head.text.stop :]]
    else:
        parts.append(b"\n")
    return b"".join(parts)


# -- the engines -----------------------------------------------------------


class RcsLite:
    """One RCS file, read and written in Python."""

    #: Nothing stays open between calls (see `LocalFileStorage._close()`).
    owns_handle = False

    def __init__(self, path: Path) -> None:
        # Resolved, so that replacing the file does not replace a symlink to it.
        self.path = path.resolve()

    def _read(self) -> bytes:
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return _EMPTY_FILE

    def log(self, limit: int | None = None) -> list[dict]:
        data = self._read()
        entries = []
        for revision in _parse(data, head_only=limit == 1).trunk[:limit]:
            log = _unquoted(data[revision.log]).decode(errors="replace")
            author, log = _decode_author(revision.author, log)
            # Local time without an offset, like the other storages.
            date = revision.date.astimezone().replace(tzinfo=None).isoformat()
            entries.append({"ver": revision.num, "date": date, "author": author, "log": log})
        return entries

    def _text(self, version: str | None) -> bytes:
        data = self._read()
        trunk = _parse(data, head_only=version is None).trunk
        if version not in (None, *(revision.num for revision in trunk)):
            raise KeyError(version)
        lines: list[bytes] = []
        for i, revision in enumerate(trunk):
            stored = _unquoted(data[revision.text])
            lines = _apply(lines, stored) if i else _lines(stored)
            if version in (None, revision.num):
                break
        return b"".join(lines)

    def checkout(self, version: str | None = None) -> str:
        """Folded like a page saved by the wiki, so a CRLF revision made elsewhere compares equal to its file."""
        return _for_simple_rcs(self._text(version).decode(errors="replace"))

    def diff(self, version_a: str, version_b: str) -> str:
        before, after = (self.checkout(version).splitlines() for version in (version_a, version_b))
        lines = difflib.unified_diff(before, after, f"Version {version_a}", f"Version {version_b}", lineterm="")
        return "".join(f"{line}\n" for line in lines)

    def commit(self, content: str, *, author: str, log: str = "") -> str:
        self._append(_for_simple_rcs(content).encode(), author, log)
        return self.log(limit=1)[0]["ver"]

    def _append(self, text: bytes, author: str, log: str) -> None:
        # The name GNU RCS locks and writes under, so `ci` and the wiki exclude each other.
        new = self.path.with_name(f",{self.path.name.removesuffix(_SUFFIX)},")
        try:
            fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
        except FileExistsError:
            logger.error("%s exists: another RCS command is running, or one was killed and left it behind", new)
            raise
        try:
            with open(fd, "wb") as file:
                file.write(append_revision(self._read(), text, author=author, log=log))
                file.flush()
                os.fsync(fd)
            new.replace(self.path)
        except BaseException:
            new.unlink(missing_ok=True)
            raise


class GnuRcs(RcsLite):
    """The same file through GNU RCS: `ci` saves and `co` checks out.

    The log is still read in Python. `rlog` prints a message as it is, so a
    message holding a separator line looks like another revision.
    """

    @staticmethod
    def is_installed() -> bool:
        return all(shutil.which(command) for command in ("rcs", "ci", "co"))

    @staticmethod
    def _run(*command: str | Path) -> subprocess.CompletedProcess[bytes]:
        # RCSINIT holds a user's default options. The name is who holds the lock while saving.
        env = {k: v for k, v in os.environ.items() if k != "RCSINIT"} | {"LC_ALL": "C", "LOGNAME": "moziwiki"}
        with subprocess.Popen(  # noqa: S603 -- no shell; every file is an absolute path
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=_COMMAND_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired as exc:
                # Not SIGKILL: RCS would leave its lock file, and the page could not be saved again.
                os.killpg(process.pid, signal.SIGTERM)
                process.communicate()
                raise OSError(f"{command[0]} did not finish") from exc
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    def _text(self, version: str | None) -> bytes:
        # Not left to `co`, which answers a number that does not exist with the one below it
        # and can crash on a damaged file.
        if version not in (None, *(entry["ver"] for entry in self.log())):
            raise KeyError(version)
        done = self._run("co", "-q", "-ko", f"-p{version or ''}", self.path)
        if done.returncode:
            raise SimpleRCSCorruptionError(done.stderr.decode(errors="replace"))
        return done.stdout

    def _append(self, text: bytes, author: str, log: str) -> None:
        def run(*command: str | Path) -> None:
            done = self._run(*command)
            if done.returncode:
                message = done.stderr.decode(errors="replace").strip()
                logger.error("%s failed for %s: %s", command[0], self.path, message)
                raise OSError(message)

        data = self._read()
        rcs = _parse(data)  # all of it: `rcs` and `ci` can crash on a damaged file
        trunk = rcs.trunk[:1]
        if trunk:
            # `ci` wants the lock; one left by somebody else is broken first.
            if any(lock.endswith(f":{trunk[0].num}") for lock in data[rcs.locks].decode().split()):
                run("rcs", "-q", "-M", f"-u{trunk[0].num}", self.path)
            run("rcs", "-q", f"-l{trunk[0].num}", self.path)
        elif not self.path.exists():
            run("rcs", "-q", "-i", "-ko", "-t-", self.path)
        date = max([datetime.now(UTC), *(revision.date for revision in trunk)])
        author, log = _encode_author(author, log)
        with tempfile.TemporaryDirectory() as directory:
            # `ci` takes a working file and deletes it, so never the live page.
            working = Path(directory, self.path.name.removesuffix(_SUFFIX))
            working.write_bytes(text)
            number = _next_number(trunk[0].num if trunk else "")
            when = f"-d{date:%Y/%m/%d %H:%M:%S} UTC"
            run("ci", "-q", f"-f{number}", when, f"-w{author}", f"-m{log}", self.path, working)


# -- the storage -----------------------------------------------------------


def has_rcs_history(root: Path, rcs_dir: str) -> bool:
    """Raises when an `rcs_dir` cannot be listed. Taken for "none", it would let
    another engine start a second history beside it."""
    for folder, dirnames, filenames in os.walk(root):
        path = Path(folder, rcs_dir)
        # A link whose target is out of reach is among the file names.
        found = rcs_dir in dirnames or (rcs_dir in filenames and not path.is_file())
        if found and any(name.endswith(f".md{_SUFFIX}") for name in os.listdir(path)):
            return True
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
    return False


class RcsFileStorage(LocalFileStorage):
    def __init__(self, root: Path | str, engine: type[RcsLite] = RcsLite, rcs_dir: str = "RCS") -> None:
        # As `history_dirname` this also keeps every such folder out of the page and attachment lists.
        super().__init__(root, rcs_dir)
        self.rcs_dir = rcs_dir
        self.engine = engine

    def _open_history(self, history_path: Path) -> SimpleRCS:
        return self.engine(history_path)

    def _history_fs_path(self, rel_path: str) -> Path:
        page_path = self._page_fs_path(rel_path)
        return page_path.parent / self.rcs_dir / f"{page_path.name}{_SUFFIX}"

    def check_usable(self) -> None:
        super().check_usable()
        if self.engine is GnuRcs and not GnuRcs.is_installed():
            logger.error("WIKI_ENGINE=rcs needs the rcs, ci and co commands: install GNU RCS or use rcslite")
            raise StorageMisconfiguredError

    def _normalize_rel_path(self, path: str, **options: bool) -> str:
        rel_path = super()._normalize_rel_path(path, **options)
        if self.rcs_dir in rel_path.split("/"):
            raise InvalidPagePathError(path, f"a folder named {self.rcs_dir} holds page history")
        return rel_path

    def list_history_paths(self) -> list[str]:
        self._check_root_is_usable()
        paths = []
        try:
            for folder, dirnames, filenames in _walk_tree(self.root):
                dirnames[:] = [name for name in dirnames if name == self.rcs_dir or not name.startswith(".")]
                if folder.name != self.rcs_dir or folder == self.root:
                    continue
                dirnames.clear()
                pages = (name.removesuffix(_SUFFIX) for name in filenames if name.endswith(_SUFFIX))
                parent = folder.parent.relative_to(self.root)
                paths += [(parent / page).as_posix() for page in pages if _is_page_filename(page)]
        except OSError as exc:
            logger.error("list_history_paths: cannot read %s: %s", exc.filename, exc)
            raise StorageAccessError(str(exc.filename)) from exc
        return sorted(paths)

    def _remove_stray_zero_commit_history_file(self, rcs: SimpleRCS, history_path: Path, rel_path: str) -> None:  # noqa: ARG002
        """Only folders to undo: opening an RCS file does not create it."""
        with contextlib.suppress(OSError):
            history_path.parent.rmdir()
        self._remove_empty_ancestor_directories(history_path.parent.parent)

    # What follows refuses things SimpleRCS cannot store and RCS can.

    def _check_no_history_directory_collision(self, rel_path: str) -> None:
        pass

    def _history_is_unreadable(self, history_path: Path, entries: list[dict]) -> bool:  # noqa: ARG002
        return False

    @staticmethod
    def _refuse_unstorable_text(rel_path: str, fields: Iterable[tuple[str, str]]) -> None:
        pass

    @staticmethod
    def _refuse_an_unstorable_capture(rel_path: str, caller: str, live_content: str, detail: str) -> None:
        pass
