"""Exceptions raised by the wiki storage layer.

Kept independent of any web framework — `wiki_api.errors` maps these to
HTTP responses, so the storage layer stays importable and unit-testable
without FastAPI in the loop.
"""


class WikiStorageError(Exception):
    """Base class for all storage-layer errors."""


class PageNotFoundError(WikiStorageError):
    def __init__(self, path: str) -> None:
        self.path = path
        super().__init__(f"Page not found: {path!r}")


class VersionNotFoundError(WikiStorageError):
    def __init__(self, path: str, version: str) -> None:
        self.path = path
        self.version = version
        super().__init__(f"Version {version!r} not found for page {path!r}")


class InvalidPagePathError(WikiStorageError):
    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"Invalid page path {path!r}: {reason}")


class PageEncodingError(WikiStorageError):
    """Raised when a page's on-disk `.md` file exists but isn't valid UTF-8 text.

    Distinct from `InvalidPagePathError`, which is about the *path* being
    unacceptable -- here the path is fine and the file exists, the bytes on
    disk just aren't decodable as text (e.g. a file synced in from an
    editor/tool that wrote a different encoding, or a non-text file that
    happens to match the `*.md` glob). `reason` is `str(UnicodeDecodeError)`,
    which is safe to expose as-is (byte offset + codec name, no filesystem
    path in it) -- unlike the raw `OSError` text `write_page()` has to keep
    out of `InvalidPagePathError` (see local.py's write_page).
    """

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"Page {path!r} is not valid UTF-8 text: {reason}")


class StorageMisconfiguredError(WikiStorageError):
    """Raised when the storage root itself isn't usable -- e.g. `WIKI_ROOT`
    points at a regular file instead of a directory (or a directory that
    used to be there got replaced by one after the process started).

    Distinct from every other exception here: those are all about a
    specific *page path* being invalid/not-found/conflicting, which is
    meaningful, client-facing information. This one means the *deployment*
    is broken, which the client can't do anything about and shouldn't be
    told the server's real filesystem layout for (see `wiki_api.errors` --
    mapped to a generic 500, message intentionally doesn't repeat the path
    -- that's logged server-side by the caller instead). Found auditing
    this: without a proactive check, a file-shaped WIKI_ROOT made
    `list_page_paths()`'s `rglob()` silently return `[]` (a real wiki looks
    "empty" instead of "misconfigured") and made writes fail with an
    `InvalidPagePathError` that wrongly blamed the client-supplied page
    path instead of the actual root problem.
    """

    def __init__(self) -> None:
        super().__init__("Storage root is misconfigured (not a directory) -- see server logs")


class StorageAccessError(WikiStorageError):
    """Raised when the OS denies access to a path under `WIKI_ROOT` that a
    storage operation needed to check/read/write -- most commonly a
    `PermissionError` from a containing directory with restrictive
    permissions (a realistic scenario for a Dropbox/JuiceFS-synced or
    admin-locked-down subtree -- see `storage/local.py`'s module docstring
    on that use case; `pathlib.Path.exists()`/`is_file()` only swallow
    OSErrors shaped like "doesn't exist" -- ENOENT/ENOTDIR/EBADF/ELOOP --
    and re-raise everything else, including EACCES).

    Distinct from `StorageMisconfiguredError` (that's specifically about
    `WIKI_ROOT` itself not being a directory) and from
    `InvalidPagePathError` (that's about the client-supplied path being
    unacceptable -- here the path is fine, the OS just won't let this
    process touch it right now). Mapped to a generic 500, like the other
    storage-environment exceptions: not the client's fault, and a
    different request input wouldn't avoid it. Found auditing this in
    round 10: round 9 already fixed the identical gap one router over, in
    `routers/assets.py`'s asset-serving route -- this is the same fix
    applied to the core page storage methods that route was never meant
    to cover.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        # The path is kept on the instance for logging and NOT put in the
        # message, because the message is what a 500 response body says and
        # this HTTP surface has no authentication. Callers raise this with
        # whatever they were touching, which for a directory walk is an
        # ABSOLUTE server path -- `GET /pages` on a vault with one unreadable
        # subdirectory used to answer any caller with the deployment's
        # filesystem layout. `StorageMisconfiguredError` beside it already
        # withholds its detail the same way; this one said "see server logs"
        # while shipping the detail anyway (found auditing this).
        super().__init__("Cannot access a path under the wiki root -- see server logs")


class StorageCorruptionError(WikiStorageError):
    """Raised when a page's SimpleRCS history can't be trusted -- either
    SimpleRCS's own `SimpleRCSCorruptionError` (a genuinely corrupted delta
    chain: bad base64/base85, a truncated BSDIFF patch, a malformed RCS
    delta script), or a post-commit consistency check in `write_page()`
    that catches a known SimpleRCS HEAD-detection bug before it can
    silently persist/return wrong content (see `storage/local.py`'s
    `write_page` for the specific failure mode this defends against --
    ordinary content containing a word ending in "...ver" right before an
    "@mention" can make SimpleRCS misparse its own history file).

    Also raised (round 23) when a page's LIVE file is currently a POSIX
    hard link (`st_nlink > 1`) -- not corrupted data, but an unsafe
    write/delete precondition of the same "can't be safely trusted"
    shape: round 21's `_normalize_rel_path()` canonicalization closes this
    exact "two names, one physical file" hazard for symlink aliases (via
    `Path.resolve()`), but a hard link is invisible to `.resolve()`
    entirely (no traversal step involved) -- two hard-linked names would
    otherwise get two independent locks, two independently-diverging
    `.srcs` histories, and `_atomic_write()`'s rename-based replace would
    silently break the hard link on the first write through either name.
    Refusing loudly here, before any commit or write happens, turns what
    would otherwise be silent, undetected data corruption into a clear,
    safe rejection -- see `storage/local.py`'s `_refuse_if_hard_linked()`.

    Mapped to a generic 500, like `StorageMisconfiguredError`: this isn't
    bad client input and a different request wouldn't avoid it (a *later*
    write of different content might; that's not something to promise in
    an error message though).
    """

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        super().__init__(f"Storage for {path!r} appears corrupted: {reason}")


class PreconditionRequiredError(WikiStorageError):
    """Raised when a write that would DESTROY existing content carries no
    `If-Match` / `If-None-Match` at all.

    Distinct from `PageConflictError`, which is "you told me which version
    you expected and you were wrong" (412). This one is "you didn't say" --
    RFC 6585 §3's 428, whose specification text describes exactly this
    situation and nothing else: a client GETs a resource, modifies it, PUTs
    it back, and meanwhile a third party changed it, "leading to a
    conflict" the unconditional write silently resolves by discarding one
    side.

    Only raised for a write that overwrites or deletes something that
    already exists. Creating a page that isn't there yet needs no
    precondition: there is no prior content to lose, and requiring one
    would break bulk import (this wiki's own linkBrain importer, a
    first-class workflow per docs/SPEC.md) for a conflict that cannot
    happen on a fresh path.
    """

    def __init__(self, path: str, operation: str = "write") -> None:
        self.path = path
        self.operation = operation
        # The If-None-Match half of the remedy is offered only where the
        # caller can actually act on it. `routers/pages.py`'s DELETE declares
        # no If-None-Match parameter at all -- its own comment explains why
        # ("there's no 'create-only' concept for a delete") -- and storage
        # gates the delete on `if_match is None`, so a client that did
        # exactly what this message told it to got the identical 428 back
        # forever (found auditing this in round 47). Keyed on the operation
        # rather than dropped for everyone: for a PUT it is the correct and
        # useful second option, and the route's own 428 description says so.
        if operation == "delete":
            remedy = "Send If-Match with the version you read."
        else:
            remedy = "Send If-Match with the version you read (or If-None-Match to create only)."
        super().__init__(
            f"{path!r} already exists -- this {operation} would discard its current content. {remedy}",
        )


class PageConflictError(WikiStorageError):
    """Raised when a write's `If-Match` / `If-None-Match` precondition fails."""

    def __init__(self, path: str, expected_version: str | None, current_version: str | None) -> None:
        self.path = path
        self.expected_version = expected_version
        self.current_version = current_version
        super().__init__(
            f"Version conflict on {path!r}: expected {expected_version!r}, found {current_version!r}",
        )


class DestinationExistsError(WikiStorageError):
    """Raised when `move_page()`'s destination is already taken.

    A distinct type from `PageConflictError`, not a reuse of it, because
    the two are different HTTP answers and `errors.py`'s own conflict
    handler says so: `PageConflictError` is always 412, because it always
    means the CLIENT stated an expectation (`If-Match`/`If-None-Match`)
    that turned out to be false; this one is 409, a conflict the server
    discovered on its own with nothing for the client to have predicted.

    `occupied_by_history` distinguishes the two ways a destination can be
    taken. A live page there is obvious. A path with only `.srcs` and no
    live file is a SOFT-DELETED page -- invisible to `GET`, so a caller can
    reasonably believe the name is free -- and moving onto it would
    overwrite that page's entire past to make room. Saying which one it is
    is the difference between "pick another name" and "that name is
    haunted, here is why".
    """

    def __init__(self, path: str, *, occupied_by_history: bool = False) -> None:
        self.path = path
        self.occupied_by_history = occupied_by_history
        detail = (
            "a deleted page still holds that path's history -- moving onto it would destroy that page's past"
            if occupied_by_history
            else "a page already exists there"
        )
        super().__init__(f"Cannot move to {path!r}: {detail}.")


#: Failures reading ONE page that a wiki-wide sweep can shrug off -- the page
#: just doesn't contribute what it would have, and stays a valid resolution
#: TARGET by filename/path even though it wasn't read as a link/tag SOURCE.
#: Named once, here, rather than as a literal tuple at each call site (round
#: 46) -- `WikiStorage.alias_index()`'s `build()` and
#: `LocalFileStorage._embed_source_for_scan()` each classified this set
#: independently, and a scan that lets a NEW `WikiStorageError` subclass
#: through unclassified either wrongly aborts a sweep that should have
#: degraded, or wrongly degrades one that should have aborted (the exact
#: distinction `StorageMisconfiguredError`'s absence from this tuple exists
#: to draw -- a deployment-level failure must propagate, not be swallowed
#: here, or the caller reports a broken deployment as a clean, complete
#: answer). `_embed_source_for_scan()` deliberately narrows this FURTHER by
#: also excluding `PageNotFoundError` -- see that method's own comment for
#: why a page vanishing there cannot mean the same thing it means here.
PAGE_LEVEL_READ_ERRORS = (
    PageNotFoundError,
    InvalidPagePathError,
    PageEncodingError,
    StorageCorruptionError,
    StorageAccessError,
)
