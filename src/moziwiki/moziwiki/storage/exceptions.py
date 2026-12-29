"""Exceptions raised by the wiki storage layer.

Kept independent of any web framework — `moziwiki.errors` maps these to
HTTP responses, so the storage layer stays importable and unit-testable
without FastAPI in the loop.
"""

import unicodedata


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
    told the server's real filesystem layout for (see `moziwiki.errors` --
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


class UnstorableTextError(StorageCorruptionError):
    """Raised when text a caller supplied cannot be committed to this
    wiki's history format at all, refused BEFORE anything is written.
    Round 56.

    The parent class's other raise sites all report damage that has
    already happened. This one reports damage that has been PREVENTED,
    which is the whole point: SimpleRCS locates a block by an unanchored
    `rfind` for `b"ver @"`/`b"version @"`, so an ordinary sentence can
    carry a block header into the middle of a block and mis-locate it
    permanently (see `storage/local.py`'s `_cannot_be_stored_in_srcs()`
    for the two ways that happens and the measurements). Every earlier
    defense fired after `commit()`, which cannot be undone -- so the page
    was already unreadable, and often undeletable, by the time the client
    heard about it.

    Mapped to 422, unlike the 500 the parent gets: this one IS about the
    request. A different request avoids it -- the same save with that one
    phrase reworded goes through -- which is exactly the distinction the
    parent's docstring uses to argue itself into a 500 ("a different
    request wouldn't avoid it"). Nothing is wrong with the storage here.

    Does NOT call `super().__init__`, deliberately, the same way
    `LiveFileChangedError` above doesn't. The parent's "Storage for 'x.md'
    appears corrupted" prefix would be false -- the storage is fine -- and
    it is not a private detail: `templates/js/edit_save.js` alerts
    `detail` verbatim, so that sentence is what an author gets told about
    a page that is perfectly healthy and simply refused their wording.

    The message names the field rather than the offending phrase. Echoing
    the phrase back would be friendlier and is not worth it: the value can
    be a whole document, and the marker can sit on any line of it.
    """

    def __init__(self, path: str, field: str) -> None:
        self.path = path
        self.field = field
        self.reason = (
            f"the {field} contains text this wiki's history format cannot store: a word ending in "
            "'ver'/'version' immediately before an '@', or a line ending in 'ver '/'version '. "
            "Nothing was saved -- rephrase that spot and save again"
        )
        WikiStorageError.__init__(self, f"Cannot save {path!r}: {self.reason}")


class LiveFileChangedError(StorageCorruptionError):
    """Raised when a page's LIVE `.md` file was found to be somebody else's --
    replaced, or still being written -- *while* a `write_page()`/
    `delete_page()`/`reconcile()`/`move_page()` was already in flight. Round 51.

    That first sentence used to end "detected in the instant before that
    call's own rename/unlink would have destroyed it", which named the
    original raise site as though it were the only one. There are three, and
    the other two are inside the CAPTURE, before anything has been committed
    at all:

    - the pre-rename check (round 51, the site above) -- the live file no
      longer holds what the capture read;
    - `_refuse_if_the_bytes_read_are_not_this_page()` (round 52) -- the bytes
      just read came from a different file, swapped in under the path;
    - `_refuse_if_the_file_moved_under_the_read()` (round 53) -- the bytes
      just read are not a whole file, because another program wrote to it
      inside the capture's own read window. A page an importer or a
      `cmd > page.md` is producing spends a real window holding a PREFIX of
      its output, and committing that prefix records a state that was never
      a whole file. This bullet said "another program is part-way through
      writing one" for a round, which is the claim round 54 had to scope:
      the read window is tens of microseconds, so this fires on a producer
      SATURATING it (10/10 against one pouring out 4 MB continuously) and
      not on one that pauses between chunks (0/10 at a 31.6ms cadence,
      where the half-written version is still committed 10/10). See
      `storage/local.py`'s module docstring for that table.

    Which one raised matters to the client, because only the first can fire
    after this call's own commit is already durable. The `detail` says so in
    each case, and the round-51 message's "your edit was NOT applied ... but
    this write's commit is already durable" wording belongs to that site
    alone.

    The out-of-band-capture rule (`storage/local.py`'s
    `_capture_out_of_band_content()`) records the live file's content as a
    version of its own before a write or delete touches it. That capture reads
    the file once, near the start of the operation; the rename/unlink that
    overwrites it happens at the end. An external save (Obsidian, rsync,
    Dropbox writing a temp file and renaming it over the page; `cat >`,
    `rsync --inplace` or an importer rewriting it in place) landing between
    those two points was captured by nothing and destroyed by the rename --
    on the operation's own success path, with no error and no log line.
    `_atomic_write()` and `delete_page()` now re-read the live file
    immediately before their mutating step, compare it against what the
    capture read, and raise this instead of proceeding, so the external edit
    stays on disk, where the next write or `reconcile()` captures it normally.

    Round 51 made that comparison a `stat()` tuple and round 52 made it the
    CONTENT, because `stat()` cannot see an in-place rewrite that keeps the
    file's length inside one timestamp tick. Measured with the external save
    injected at the instant after the capture returns, 50 trials per cell, in
    the shipped container on an ext4 named volume -- edits destroyed with no
    trace anywhere, `write_page()` / `delete_page()`:

        atomic save (temp file + rename)      r51  0/50, 0/50   r52  0/50, 0/50
        in-place, same length, same tick      r51 50/50, 50/50  r52  0/50, 0/50
        in-place, same length, unforced       r51 29/50, 23/50  r52  0/50, 0/50
        two atomic saves back to back         r51 22/50, 17/50  r52  0/50, 0/50

    What remains is NOT a single syscall, which is what this paragraph used
    to say. It is the check's own read-to-rename gap (measured median
    0.4-0.8us, worst single observation 15.9us, over 201 calls per page size
    in each of three runs) -- that one really is irreducible, POSIX has no
    compare-and-rename -- plus a network filesystem
    that can answer the re-read from a client-side cache, plus an external
    writer that still holds the page open and writes its bytes after the
    rename. `storage/local.py`'s module docstring is where that list is
    kept, with a measured number on each entry. This sentence used to say
    the docstring "lists all three", and a total stated here is the one
    thing this file cannot keep true: the third entry has since been split
    into three sub-shapes with different outcomes, so "three" was wrong
    within a round of being written and nothing failed. Read the list, do
    not count it from here (`AGENTS.md`'s `office.py` paragraph is entirely
    about this rot).

    Round 53 replaced "not measured here" with a number: the NFS one loses
    32/100 and 33/100 of another client's same-length in-place edits against
    0/100 for the same harness without NFS, and the writer holding the page
    truncated across the whole window is 10/10 and 10/10 -- announced now
    (see `_warn_if_the_capture_looks_torn()`) rather than silent, but not
    prevented. Round 54 added the number that was missing between those two:
    an external writer that writes in BURSTS -- the ordinary shell importer,
    `for ...; do echo ...; sleep 0.02; done > page.md` -- is refused 0/10,
    loses its whole output 10/10 on `write_page()` and 10/10 on
    `delete_page()`, and leaves a half-written `(external edit)` version in
    the page's history 10/10. It is not announced by either torn-read guard
    (the WARNING fires only on an EMPTY capture, and this one is kilobytes);
    what it does emit, since round 54, is the capture's own INFO record
    naming the version it just committed and the file the call is about to
    destroy.

    Refusing is the point: nothing is lost, and the client is told its own
    edit did not land ON DISK -- which is the part that was impossible
    before. What the client is NOT told by refusing is that the write's own
    commit is already durable: `write_page()` commits before it renames and
    SimpleRCS has no undo, so the caller's version exists at HEAD even though
    the file does not hold it. Both messages raised with this say so, and
    name the version, precisely because the history and `/recent-changes`
    would otherwise contradict the error the caller just read.

    A subclass of `StorageCorruptionError` rather than a sibling of it, and
    deliberately so: `errors.py` maps types explicitly and a type it has never
    heard of falls through to the generic `Exception` handler, which would
    answer this with a message that says nothing about what happened.
    Inheriting means Starlette's MRO lookup finds the `StorageCorruptionError`
    handler, so this class's own specific `detail` reaches the client with no
    change to a file the round-51 fix did not own -- and every existing
    `except StorageCorruptionError` in the storage layer (`write_page()`'s
    propagate-as-is branch, `PAGE_LEVEL_READ_ERRORS`) already classifies it
    correctly. The status code that would otherwise inherit with it -- 500 --
    is the part that was not right, and round 52 fixed it: by `errors.py`'s
    own stated rule this is a conflict the SERVER discovered on its own with
    no client expectation to have been wrong about, i.e. a 409, exactly like
    `DestinationExistsError` and `CompositionTwinError`. `errors.py`'s
    `_SIMPLE_DETAIL_HANDLERS` now carries that row explicitly, ahead of the
    `StorageCorruptionError` row it would otherwise inherit from; this
    paragraph used to say the row was still missing.
    """

    def __init__(self, path: str, reason: str) -> None:
        self.path = path
        self.reason = reason
        WikiStorageError.__init__(self, f"The file for {path!r} changed on disk mid-operation: {reason}")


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
    taken by a page AT THAT EXACT PATH. A live page there is obvious. A path
    with only `.srcs` and no live file is a SOFT-DELETED page -- invisible to
    `GET`, so a caller can reasonably believe the name is free -- and moving
    onto it would overwrite that page's entire past to make room. Saying
    which one it is is the difference between "pick another name" and "that
    name is haunted, here is why".

    A THIRD way a destination can be unavailable grew a type of its own in
    round 47 -- `CompositionTwinError` below: the path itself is free, but a
    DIFFERENT path in the same directory renders identically to it. This
    docstring used to say "the two ways a destination can be taken", which
    stopped being true then; the flag still distinguishes exactly two, but it
    is no longer the whole enumeration.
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


class CompositionTwinError(WikiStorageError):
    """Raised when CREATING a page -- or one of the DIRECTORIES on the way to
    it -- would put a second, canonically-equivalent spelling of one visible
    name into a single directory. Found auditing this in round 47.

    Unicode gives one visible name many byte spellings: precomposed "회의"
    versus the same syllables decomposed into Jamo, "e"+U+0301 versus
    U+00E9, and so on -- routinely produced by different IME/OS/keyboard
    layers, a real concern for this wiki's actual Korean content rather than
    a contrived one. A composition-PRESERVING filesystem (ext4, i.e. the
    deployment target; measured in this project's own container) stores both
    as two distinct files, so `write_page()` and `move_page()` would happily
    create a pair of pages that are indistinguishable to a reader, in a
    listing, and to `[[wikilink]]` resolution -- which folds to NFC and
    therefore has exactly one key for the pair. Round 47 established that no
    spelling can address either twin once the pair exists, which is why
    `markup.shortest_link_target()` deliberately gives up rather than raises
    and why `ambiguous_targets()` can only REPORT the state. Refusing at the
    one place the state gets CREATED is the other half of that conclusion.

    409, not 400/412/428, by `errors.py`'s own stated rule:
    - not 400 (`InvalidPagePathError`): the path is perfectly well-formed and
      would be accepted in any other vault; it is this vault's current
      contents that make the name unavailable.
    - not 412 (`PageConflictError`): the client stated no expectation that
      turned out false.
    - not 428 (`PreconditionRequiredError`): no precondition value makes this
      write succeed -- the collision is with a DIFFERENT path.
    - 409, like `DestinationExistsError` beside it: a conflict the server
      discovered on its own with nothing for the client to have predicted.

    A distinct type rather than a third `DestinationExistsError` flag, for
    the same reason that class's own docstring gives for not being a
    `PageConflictError`: its message hardcodes "Cannot move to", which is the
    wrong verb for a PUT, and `mcp_server._as_tool_error` renders
    `f"{type(exc).__name__}: {exc}"`, so the type name is the first thing an
    agent reads and has to name the actual condition.

    The remedy names BOTH surfaces -- `GET /pages` and the MCP `list_pages`
    tool -- because this error is raised by the storage layer and reaches
    both, and round 50 found it naming only the HTTP one. That mattered here
    more than it would anywhere else on this surface: the exact byte spelling
    of the existing twin is deliberately kept OUT of the message (see
    `existing` below), so the pointer to where to find it IS the remedy, and
    an agent has no HTTP client to follow it with. Sending an agent after a
    route it does not have leaves it reporting the operation as impossible
    when one `list_pages` call would have handed it the spelling.

    Deliberately NOT in `PAGE_LEVEL_READ_ERRORS` below. That tuple classifies
    failures READING one page which a wiki-wide sweep may shrug off, and its
    own comment says an unclassified new subclass is a bug; this one is
    raised only by a write gate, so no sweep can ever see it. Its absence
    there is the correct classification, not an oversight.

    `existing` -- the offending sibling's own rel path -- is kept on the
    instance for the server-side log and for programmatic callers, and is
    deliberately kept OUT of the message: it renders byte-differently but
    PIXEL-IDENTICALLY to what the caller just sent, so printing it produces
    "'회의.md' collides with '회의.md'", which is the confusion itself rather
    than an explanation. The message names which normal form the existing
    file is stored in instead, which is the discriminator a client can
    actually act on.

    `segment` says WHICH name collided, and is the only part of the message
    taken from anywhere but fixed prose besides `path` itself. `None` (the
    default) means the leaf -- the page's own filename. A string means one of
    `path`'s DIRECTORY segments would have been created as a second folder
    beside an identical-looking one (`_check_no_directory_composition_twin()`,
    the second half of this gate). It is a segment of the CALLER's own
    `path`, never of the sibling on disk, so it is exactly as safe to echo as
    `path` is -- and naming it is what stops the message reading as though the
    page's filename were the problem when the actual collision is three
    segments up.
    """

    def __init__(self, path: str, existing: str, *, operation: str = "create", segment: str | None = None) -> None:
        self.path = path
        self.existing = existing
        self.operation = operation
        self.segment = segment
        # `is_normalized` on the EXISTING name, not on `path`: the caller
        # already knows how it spelled its own request, and what it cannot
        # see is the spelling that is already on disk. Both forms can be
        # false at once (a name whose combining marks are in non-canonical
        # order, or one built from a singleton like U+212A KELVIN SIGN), in
        # which case there is no short name for it and "another" is the
        # honest answer -- the page listing still gives the exact bytes.
        name = existing.rsplit("/", 1)[-1]
        if unicodedata.is_normalized("NFC", name):
            form = "NFC"
        elif unicodedata.is_normalized("NFD", name):
            form = "NFD"
        else:
            form = "another"
        verb = "move to" if operation == "move" else "create"
        if segment is None:
            collision = "a page whose name looks identical already exists here"
            remedy = "Use that page's exact spelling (GET /pages, or the MCP list_pages tool, lists it)"
        else:
            collision = (
                f"its {segment!r} path segment would be a second folder whose name looks "
                "identical to a folder that already exists here"
            )
            remedy = (
                "Use that folder's exact spelling (GET /pages, or the MCP list_pages tool, lists the pages inside it)"
            )
        super().__init__(
            f"Cannot {verb} {path!r}: {collision}, "
            f"stored in {form} Unicode form -- the two names differ only in Unicode composition, "
            f"so nothing could tell them apart on screen or in a [[wikilink]]. {remedy}, "
            "or pick a visibly different name.",
        )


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
