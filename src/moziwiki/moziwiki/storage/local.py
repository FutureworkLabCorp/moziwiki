"""Local-filesystem `WikiStorage` implementation (GPC-186).

Layout convention (GPC-185 — tentative, see the wiki's History-Engines page):

    <root>/foo/bar.md                    <- live page content, plain file
    <root>/<history_dirname>/foo/bar.md.srcs   <- SimpleRCS history for that page

The history tree mirrors the page tree under a single hidden directory
(default `.srcs`) instead of a co-located `bar.md.srcs` convention, so
`root` stays a clean directory of nothing but `.md` files — friendly to
being opened directly in an editor, synced via Dropbox/JuiceFS, etc. This
is a POC-time decision, not yet confirmed with the team (GPC-185).

Out-of-band edits: because the live copy of a page is a plain `.md` file in
a directory anyone can open, content routinely arrives WITHOUT going
through this class -- someone edits the page in Obsidian, Dropbox/JuiceFS
syncs a copy in, an importer or `git checkout` rewrites it. `read_page()`
serves that file (never `checkout()`), so such an edit is immediately
visible; what it is NOT, on its own, is a version. The next
`write_page()`/`delete_page()` therefore CAPTURES it first: if the live
file disagrees with what history says HEAD is, its content is committed as
a version of its own -- authored `_CAPTURE_AUTHOR`, logged `_CAPTURE_LOG`,
never the author of the write that happens to notice it -- before the
caller's own change is applied. Without that, an Obsidian edit was silently
absorbed into whoever next hit Save, and `delete_page()` destroyed it
outright.

That capture reads the live file near the START of the operation, while the
rename/unlink that replaces it happens at the END, so for most of a round-51
audit's history the guarantee above held everywhere except inside the
operation itself: an external save landing in between was captured by
nothing and then destroyed, on the success path, with no log line. Both
destructive callers now re-check the live file in the instant before their
mutating step (`_LiveFileWitness`) and refuse rather than proceed, so the
edit stays on disk for the next write/`reconcile()` to capture -- see
`LiveFileChangedError`. Round 51 made that check a `stat()` comparison and
round 52 made it a CONTENT comparison, which is what it takes to see an
in-place rewrite (`cat > page.md`, `rsync --inplace`, any importer written in
Python) that keeps the file's length: on ext4 in the shipped container the
stat form destroyed 29 of 50 such edits on `write_page()` and 23 of 50 on
`delete_page()`, and the content form 0 of 50. `_LiveFileWitness` carries the
full table and the cost.

What remains after that is NOT one thing, and saying "the rename syscall"
was the shape of the round-51 claim this file had to correct:

* the check's own gap -- everything between reading the file and the
  `replace()`/`unlink()`. Measured over 201 calls per page size in each of
  three runs: median 0.4-0.8us, worst single observation 15.9us. POSIX has
  no compare-and-rename, so this one cannot be driven to zero.
* a network filesystem that answers the re-read from a client-side cache.
  This entry said "not measured here -- this box has no NFS mount -- and so
  not claimed as a number". Round 53 stood one up (`nfs-kernel-server`
  exporting a Docker ext4 volume from a privileged container, mounted back
  over the loopback by the same container, NFSv3/TCP, `nolock`,
  `actimeo=60`; overlayfs cannot be exported, so the export has to be a
  real volume) and ran round 51's own race harness on it: the external save
  injected at the instant after the capture returns, the writer acting as
  the OTHER client by writing through the server-side path, and the same
  harness on the same ext4 volume WITHOUT NFS as the control. 100 trials
  per cell, counting an edit that survives in neither the live file nor any
  version as destroyed:

      external writer shape          on the NFS mount   local control
      in-place, same length, write        32/100            0/100
      in-place, same length, delete       33/100            0/100
      atomic save (temp + rename), write   0/100            0/100
      atomic save (temp + rename), delete  0/100            0/100

  So the finding is real and it is now a number: on NFS the content witness
  loses roughly a third of same-length in-place edits by another client,
  where on a local filesystem it loses none. The atomic rows are the reason
  it is not worse in practice -- Obsidian, Dropbox and `rsync` without
  `--inplace` all save through a rename, which changes the file handle and
  is seen every time.
  Two things were tried and did not work, and are recorded so they are not
  tried again as if they were new. `noac`/`actimeo=0`, which this entry
  used to recommend, is the answer for code that STATS; this code reads,
  and its re-read is governed by close-to-open revalidation rather than by
  `acregmin`. And an explicit `stat()` in front of the open looked like a
  one-syscall fix in a first unpaired run (5/50 -> 0/50) and was 32/100 ->
  24/100, 33/100 -> 27/100 in an A/B inside one container -- noise, not a
  fix, so it is not in `_live_file_unchanged()`. The rate on this
  filesystem swings by a factor of six between container runs, which is why
  the A/B had to be inside one.
  One mount option makes it total rather than partial, and that one IS
  saturated enough to state from the primitive probe: `nocto` turns
  close-to-open off, which is the mechanism the re-read depends on, and at
  `nocto,actimeo=600` another client's same-length in-place rewrite was
  invisible 20/20 at each of 0.0s/0.5s/2.0s after it landed -- 60 for 60. A
  vault on an NFS mount must not be mounted `nocto`. Closing the rest needs
  either a server reporting a change attribute finer than an mtime tick
  (NFSv4.2) or a lock, which is GPC-189's territory and not this check's.
* an external writer that still HOLDS the page open: a shell redirection
  truncates the file at redirect setup and writes its output later, so the
  capture can read (and commit) a transient state and the rename can
  precede the writer's own `write()`. Round 53 split this in two and said
  so as a TWO-WAY split; round 54 measured a third shape that falls into
  neither half, so the list below is three:
  - the writer whose write lands inside the capture's own
    `open -> fstat -> read -> fstat` window AND MOVES `st_size` OR
    `st_mtime_ns` is refused (`_refuse_if_the_file_moved_under_the_read()`).
    Both qualifications are load-bearing and each was added by a round
    correcting the one before it, which is the honest shape of this entry:
    the bullet first said "the writer that is still WRITING when the
    capture reads" (round 53), which the window's width refutes -- it is
    tens of microseconds, so what is caught is a writer SATURATING it, not
    one part-way through its output (round 54); and then said the
    saturating writer "is now refused" full stop, which a same-length
    in-place writer refutes (round 55).

    THE GENERAL FACT, so this list stops being read as a partition: no
    check built on `stat()` or on the bytes we read can see a concurrent
    writer that changes neither the length nor the timestamp. Verified
    directly against an `mmap` mutator rewriting a 1,000,001-byte page in
    place: across the capture's own `open -> fstat -> read -> fstat`,
    `st_size` was identical, `st_mtime_ns` was identical TO THE NANOSECOND,
    and `len(read) == st_size` -- so `moved` and `grew` are both False --
    while the bytes read were a mix of two whole states (A=478,752
    B=521,248 in the run that caught one). A digest does not help either:
    a torn read is self-consistent. The bullets below are MEASURED
    EXAMPLES, not a partition, and a shape absent from them is not
    thereby covered.

    Measured on the shape it was measured on and no wider -- a real
    `cmd > page.md` pouring
    4,148,894 bytes out continuously (65,000 `echo`s, 0.41-0.49s of
    unbroken writing), capture fired 200ms in, 10 trials per cell,
    re-measured in round 54: refused 10/10, the producer's bytes lost
    0/10 (round 52's witness already had that), and the PREFIX committed
    as an `(external edit)` version -- a version of a state that was never
    a whole file -- 10/10 before this check and **0/10** now, on
    `write_page()` and `delete_page()` alike.
  - the writer that pauses between chunks, which is the ORDINARY importer
    and gets neither of the two things round 53 bought. Same harness, same
    `/bin/sh`, the only variable being a `sleep` in the producer's loop
    (cadence below is the producer's own wall time / chunks, so it
    includes the fork of `sleep`), 10 trials per cell, write / delete:

        producer      refused       by THIS check  half-written  output
        cadence                                     version       lost
        continuous    10/10 10/10   10/10 10/10      0/10  0/10    0/10  0/10
        4.8ms          1/10  2/10    0/10  0/10     10/10 10/10    9/10  8/10
        9.6ms          2/10  1/10    0/10  0/10     10/10 10/10    8/10  9/10
        31.6ms         0/10  0/10    0/10  0/10     10/10 10/10   10/10 10/10

    (each cell is `write_page()` then `delete_page()`).

    The few refusals in the intermittent rows are the round-52 pre-rename
    witness, not this check: a producer asleep between `write()`s presents
    a still, self-consistent prefix, and a whole `write_page()` that takes
    the capture path fits inside a 30ms pause with room to spare (round 54
    measured it on a 1 KB page, 200 calls: median 0.47ms, p95 0.61ms, worst
    1.63ms), so the pre-rename re-read matches too. At
    31.6ms the ordinary shell importer
    (`for i in $(seq 1 40); do echo ...; sleep 0.02; done > p.md`) loses
    its whole output 10/10 and leaves a half-written `(external edit)`
    version in the page's permanent history 10/10, and round 54 measured
    **0 log records at INFO or above** for it -- neither guard can see it
    (`_warn_if_the_capture_looks_torn()` fires only on an EMPTY capture and
    these are kilobytes), which is the one thing round 54 did change: see
    the capture's own INFO record at the end of
    `_capture_out_of_band_content()`.
    A check AFTER the rename was measured before it was written off, since
    "the live file changed again in the instant after this app wrote it"
    sounds like exactly this producer. It is not. One stat at the moment
    the call returns fires 0/10 on the shell importer at 31.6ms, 0/10 on
    an importer that reopens the page by name for each chunk
    (`echo ... >> p.md`), and 0/10 with no external writer at all -- quiet,
    and blind. It is blind for a structural reason worth keeping: `>` holds
    the descriptor it truncated at redirect setup, our rename ORPHANS that
    inode, and the producer goes on writing into a file that is no longer
    at any path, so the path this app just wrote never changes again.
    Giving the stat a 50ms settle first does not rescue it -- still 0/10
    and 0/10 on the shell importer, 9/10 and 10/10 on the reopen-by-name
    one -- and it costs everything: an honest out-of-band save (temp file
    + rename, i.e. Obsidian) landing 5ms or 30ms after the call fires it
    **10/10 in all four cells**. Out-of-band editing is this storage's
    first-class supported scenario, so a signal that fires on every one of
    those is worse than the silence. The quiet form sees nothing and the
    form that sees anything cries wolf; the residual stays open.
  - the writer that HOLDS the page truncated across the whole window --
    round 52's own `torn3.py`, a command that computes before it prints a
    word -- is NOT closed and cannot be. It presents a file that never
    moves, and nothing observable at that instant distinguishes it from a
    page somebody really emptied. Re-measured on this tree: **10 out of 10
    trials on `write_page()` and 10 out of 10 on `delete_page()`** (round
    52's own 4/4 harness reproduces at 4/4 unchanged), leaving history
    asserting that an external edit emptied the page. The residual has no
    upper bound in principle: a writer paused for longer simply widens the
    window, and no number of observations closes it.
    What DID change is that it is no longer silent. Round 52 measured zero
    log records at INFO or above for all 4/4; `_warn_if_the_capture_looks_
    torn()` now announces every one of them at WARNING (10/10 and 10/10),
    which is the difference between a documented risk and a hidden one.
    Refusing instead would refuse honest truncations, which is worse than
    the bug.

That capture is driven by the next write, not by watching the filesystem,
which leaves a page nobody writes again out of `get_history()`/
`get_recent_changes()` indefinitely. `reconcile()` closes that: one sweep
applying the same rule to every page, on demand. No index and no watcher
-- it compares content against HEAD directly, which is exact and needs no
stored state to stay honest (~35ms over this wiki's 110 pages; an mtime
pre-filter is not usable here, see `reconcile()`'s own docstring).

Delete semantics: `delete_page()` removes the live `.md` file but leaves its
`.srcs` history in place, with one last tombstone commit (`log="[deleted]"`)
appended. This is a deliberate soft-delete: nothing in a reverse-delta
history should be silently destroyed, and it leaves the door open for a
future "restore" endpoint that just re-commits an old `checkout()`.

Concurrency: a per-page `threading.Lock` (held only for the process
lifetime of one `LocalFileStorage` instance — see `moziwiki.dependencies`)
serializes *all* access to a given page — reads included, not just writes —
across threadpool threads. Earlier versions of this file only locked
`write_page`/`delete_page`, which let a concurrent read observe SimpleRCS's
`.srcs` file mid-mutation (it rewrites in place via seek+write+truncate, not
an atomic rename) and return corrupted content; every method that opens a
page's `.srcs` file now takes the same lock. This buys correctness, not
throughput — two reads of the *same* page are serialized too — which is an
acceptable trade for a POC. It is still not a substitute for the proper
concurrency design tracked in GPC-189 (it does nothing across multiple
worker processes, since the lock table is in-process memory). The lock
table itself (`self._locks`) is a `weakref.WeakValueDictionary`, not a
plain dict — see `__init__`'s comment — so a burst of requests for
distinct/nonexistent paths (a 404 scan, say) doesn't grow it forever.

Known, deliberately-not-fixed-here limitations (proportionate to POC scope):
- Case-insensitive-but-case-preserving filesystems (macOS APFS default,
  Windows) let two differently-cased paths (`notes/a.md` vs `Notes/A.md`)
  alias to the same file; an unconditional write under the second spelling
  silently overwrites the first. Fixing this generally means deciding on a
  normalization policy (reject vs. case-fold) — a real design question, not
  a quick patch, so it's left open rather than guessed at here. Note this
  is CASE only: the neighbouring Unicode-COMPOSITION question (`회의.md`
  precomposed vs. Jamo-decomposed, two real files on ext4) was settled the
  other way in round 47 and is refused on creation — for a page's own name
  by `_check_no_composition_twin()`, and for each DIRECTORY on the way to it
  by `_check_no_directory_composition_twin()`. The two look alike and are
  not the same question, and this fix must not be read as having absorbed
  the case one.
- `get_history`/`get_version`/`diff_versions` scan a page's full commit log
  to validate a requested version exists; for pages with very long history
  this is O(history length) per request. No caching/indexing yet.
"""

import contextlib
import errno
import functools
import hashlib
import logging
import os
import posixpath
import re
import stat
import sys
import threading
import unicodedata
import uuid
import weakref
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from simple_rcs.simple_rcs import SimpleRCS, SimpleRCSCorruptionError

from moziwiki import markup, render
from moziwiki.config import _has_control_character
from moziwiki.storage.base import (
    Diff,
    ExternalChange,
    ExternalChangeReport,
    ExternalChangeVerdict,
    GraphEdge,
    HistoryEntry,
    LinkGraph,
    MoveResult,
    OrphanReport,
    PageContent,
    PageInfo,
    ReconcileFailure,
    ReconcileReport,
    WikiStorage,
)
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

logger = logging.getLogger(__name__)

# Headroom under common OS limits (POSIX NAME_MAX=255 bytes/segment,
# macOS PATH_MAX=1024) once the `.srcs` history tree doubles the nesting
# and appends its own suffix. Validating up front turns a would-be 500
# (OSError from the OS itself) into a clean 400.
_MAX_SEGMENT_BYTES = 200
#: UTF-8 BYTES, not Python string length -- found auditing this in round
#: 42. This was `_MAX_PATH_CHARS`, checked via a bare `len(path)`
#: (Unicode CODE POINTS) -- even though its own comment above justifies
#: the cap in exactly the same POSIX-NAME_MAX/macOS-PATH_MAX BYTE terms
#: `_MAX_SEGMENT_BYTES` (right above it) already correctly measures in
#: bytes, and this exact class of bug (a length cap measured in the wrong
#: unit for a UTF-8-heavy deployment) is the SAME one rounds 26/31/32
#: already fixed for `content`/`message`/`author` -- see
#: `schemas._MAX_CONTENT_BYTES`'s own docstring for the canonical example:
#: "a Korean team, per the futureworklab.co.kr domain... every character
#: costs 3 bytes in UTF-8". A 400-character path built mostly of 3-byte
#: Korean segments is up to ~1200 real bytes -- 3x this cap's own intended
#: bound, and used to sail through the character-counting check
#: completely untouched, right up until it hit a REAL OS-level
#: `ENAMETOOLONG`/`OSError` this check exists specifically to turn into a
#: clean 400 instead. Renamed from `_MAX_PATH_CHARS` to `_MAX_PATH_BYTES`
#: to match; the numeric value (400) is UNCHANGED -- for a pure-ASCII path
#: (1 byte/char) this is a no-op, so every existing pure-ASCII caller/test
#: is unaffected.
_MAX_PATH_BYTES = 400

# Aggregate cap, across every page read within ONE get_backlinks()/
# get_link_graph() call, on how many total UTF-8 bytes of page content this
# class will hold in `page_content` at once -- found auditing this in round
# 41. Both methods read EVERY page's full content into memory simultaneously
# (see each method's own extensive comment on why: a two-pass design,
# reading everything up front, is what closes a real concurrent-delete race
# round 20/22 already fixed) -- but until this fix, that had no aggregate
# budget at all, only `schemas.py`'s PER-WRITE `_MAX_CONTENT_BYTES` (~20MB)
# cap. An unauthenticated client (no auth exists in this POC, GPC-188) could
# write enough distinct pages each near that per-write cap -- an entirely
# ordinary sequence of otherwise-valid PUT requests, no exploit needed -- to
# force a single `GET /pages/{path}/backlinks` or `GET /graph` request to
# buffer an unbounded amount of memory (100 pages at ~20MB each is already
# ~2GB for ONE request), a real, if simple, unauthenticated memory-
# exhaustion DoS this POC's own per-write cap alone never actually bounded.
#
# ~500MB: generous headroom over any REALISTIC wiki corpus at this POC's own
# documented scale (docs/SPEC.md §6), while still bounding the worst case to
# a fixed, finite ceiling instead of "however much content a client chooses
# to write" -- 25x a single page's own 20MB cap, so an ordinary wiki with
# room for dozens of substantial, genuinely-large pages is never affected;
# only a corpus specifically inflated well past normal use trips it.
#
# Enforced via graceful degradation, not a hard failure -- see
# `_read_page_content_within_aggregate_budget()`'s own docstring for why: a
# page whose content couldn't be read due to the budget is treated exactly
# like a page that's unreadable for any OTHER reason (a non-UTF-8 *.md
# file, an OSError) -- both methods' own pre-existing `str | None` handling
# already keeps such a page as a valid resolution TARGET/graph node while
# simply not scanning it as a link/tag SOURCE, so reusing that exact
# machinery here means backlinks/the graph degrade to "some `[[links]]`
# from a still-unread page are missing" rather than a 500 that breaks the
# feature for the ENTIRE wiki over one oversized corpus.
_MAX_AGGREGATE_SCAN_BYTES = 500_000_000


# Attribution for a capture commit -- the commit `write_page()`/
# `delete_page()` make on their caller's behalf to record content that
# reached the live `.md` file WITHOUT going through this API (a page
# edited straight in Obsidian/an editor, synced in via Dropbox/JuiceFS,
# `git checkout`, an importer -- all workflows this module's own docstring
# explicitly supports).
#
# A distinct author, NOT the `author` of the write that happens to be
# capturing it (which is what this originally shipped with): the person
# making THIS edit did not make the edit being captured, and the whole
# point of capturing it is that history should stop lying about what
# happened to a page. Attributing someone else's out-of-band edit to
# whoever next hit Save in the browser is exactly the lie -- it shows up
# under their name in `get_history()` and in the wiki-wide
# `get_recent_changes()` feed a human reads.
#
# `_CAPTURE_LOG` deliberately mirrors `delete_page()`'s existing
# `log="[deleted]"` tombstone convention: a bracketed, machine-recognizable
# marker in the log field is already how this storage records "this commit
# was made by the system, not typed by a person".
#
# Neither value may be blank: this class treats a commit whose author AND
# date both come back blank as SimpleRCS's documented corrupted-parse
# shape (see `get_version()`/`write_page()`'s own checks), so a
# blank-authored capture commit would be indistinguishable from real
# corruption on every subsequent read.
_CAPTURE_AUTHOR = "(external edit)"
_CAPTURE_LOG = "[external edit]"

# The one spelling of the history file suffix. `_history_fs_path()` builds a
# path with it and `list_history_paths()` strips it back off; two literals
# would be two chances for those to stop being inverses of each other.
_HISTORY_SUFFIX = ".srcs"

# The only three ASCII characters that a NON-ASCII character can canonically
# normalize onto -- found auditing this in round 47, and the reason
# `_check_no_composition_twin()`'s fast path is not the bare `name.isascii()`
# it looks like it should be.
#
# Canonical equivalence is "same NFD". An ASCII string is its own NFD, so
# another string is canonically equivalent to it only if that string's NFD is
# that same pure-ASCII sequence. A canonical decomposition is either a
# SINGLETON (one codepoint -> one other codepoint) or a starter followed by
# combining marks, and every combining mark is >= U+0300, i.e. never ASCII --
# so the only way a non-ASCII character can fold onto an ASCII one is a
# singleton whose target is ASCII. Enumerating all 0x110000 codepoints finds
# exactly three (Unicode 15.1): U+037E GREEK QUESTION MARK -> ';',
# U+1FEF GREEK VARIA -> '`', U+212A KELVIN SIGN -> 'K'. So `Report;.md` and
# `K.md` DO have non-ASCII twins, and "an ASCII name has only one spelling"
# -- the obvious-sounding claim this fast path was first written on -- is
# false as stated.
#
# A literal rather than derived at import: the enumeration costs ~0.1-0.9s,
# far too slow to pay on every process start. `tests/test_local_storage.py`
# re-derives it from `unicodedata` instead, so a Unicode data bump that adds
# a fourth turns the suite red rather than silently opening a hole here.
_ASCII_WITH_A_NON_ASCII_TWIN = frozenset(";`K")


def _is_tombstone_log(log: str) -> bool:
    """True if a commit's log field is one of this storage's own markers
    for "there is no page here": `delete_page()`'s `[deleted]` or
    `move_page()`'s `[moved to <dest>]`.

    Both tombstones commit EMPTY content, which is what makes this worth a
    named predicate rather than a content check -- found auditing this in
    round 47. `write_page()`'s no-op guard asks "would this commit change
    anything" by comparing the caller's content against HEAD, and a
    recreate of a soft-deleted (or moved-away) page with blank content
    compares equal to a tombstone and looked like a no-op. It is not: the
    commit would change whether the page exists at all. Only the log field
    can tell the two apart -- but the log field ALONE must not decide it
    either, because it is the caller's own `message`: `write_page()` asks
    `_is_tombstone_head()` below for both halves (round 48).

    `external_changes()` draws the same distinction for its own reason (a
    page that left through the front door is not an external change), and
    shares this so the convention has one spelling rather than two.
    """
    return log == "[deleted]" or log.startswith("[moved to ")


def _is_tombstone_head(log: str, content: str) -> bool:
    """True if HEAD is a tombstone this storage itself wrote: BOTH halves of
    the shape `delete_page()`/`move_page()` commit -- the marker log AND the
    empty content.

    Both halves, because the log field is the CALLER's `message`, which
    `PageWriteRequest` accepts verbatim (it validates length and control
    characters, nothing else) -- found auditing this in round 48. Keyed on
    the marker alone, a page whose HEAD message happens to be the literal
    `[deleted]` (a string an agent recording "removed a section" can simply
    type) never took `write_page()`'s no-op branch again: measured, four
    content-identical PUTs of `"hello\\n"` with `message="[deleted]"`
    committed versions 1.1, 1.2, 1.3 and 1.4, each with an empty diff
    against its parent, unbounded in the number of writes. That is exactly
    the phantom-version pollution of `get_recent_changes()` the no-op guard
    exists to prevent, reintroduced through a user-controlled field.

    The content half is not user-controlled in the same way: a tombstone
    commits `""`, so requiring it costs the guard nothing (a recreate of a
    soft-deleted page still has an empty HEAD to compare against) and takes
    the marker's authority away everywhere else.
    """
    return _is_tombstone_log(log) and not content


def _bytes_digest(raw: bytes) -> str:
    """Raw bytes reduced to a fixed-size key for equality comparison.

    Only ever compared against another digest from this function (directly,
    or through `_content_digest()` below, which is these same bytes), so the
    algorithm is an implementation detail -- what matters is that equal input
    gives equal keys and that the key does not grow with the page.
    """
    return hashlib.sha256(raw).hexdigest()


def _content_digest(content: str) -> str:
    """A page's content reduced to a fixed-size key for equality comparison.

    The same key `_bytes_digest()` gives for that content's UTF-8 encoding,
    which is what lets `_live_file_unchanged()` compare a witness taken from
    decoded text against bytes it re-reads from disk without decoding them.
    """
    return _bytes_digest(content.encode("utf-8"))


#: The `caller` labels passed to `_capture_out_of_band_content()` whose
#: operation goes on to OVERWRITE or REMOVE the live file it was asked to
#: capture. Round 51: only these two get the warning on the non-UTF-8 branch,
#: because only for these two is "these bytes are about to be destroyed"
#: true -- `reconcile()` touches no live file at all, and `move_page()`
#: renames it to its new name with its bytes intact.
#:
#: That is a statement about the file being CAPTURED, and round 52 had to
#: say so out loud: `move_page()` destroys nothing at the source and used to
#: destroy whatever had appeared at the DESTINATION, which this set's
#: membership rule never had an opinion about. Its rename is guarded by
#: `_refuse_if_destination_appeared()` instead of by a witness, because the
#: thing it must not overwrite is a file this operation never read.
_CALLERS_THAT_DESTROY_THE_LIVE_FILE = frozenset({"write_page", "delete_page"})


class _LiveFileWitness(NamedTuple):
    """WHAT `_capture_out_of_band_content()` found at the live path, as
    content rather than as metadata. Round 51, reworked in round 52.

    `exists` is False for the one case where the capture found no file at all
    (`_NO_LIVE_FILE` below); otherwise `size`/`digest` describe the exact
    bytes it read -- including bytes it could not decode, so the non-UTF-8
    page that the capture declines to commit is witnessed like any other.
    Compared against a fresh read of the path immediately before the
    rename/unlink that would destroy it (`_live_file_unchanged()` below).

    Round 51 built this out of `os.fstat()` -- `(dev, ino, size, mtime_ns)`
    -- on the argument that `ino` catches an external atomic save (temp file
    + rename: Obsidian, rsync, Dropbox) and `size`/`mtime_ns` catch an
    in-place rewrite of the same inode. The first half held; the second did
    not, and it was the half that mattered, because an in-place rewrite is
    what `cat > page.md`, shell redirection, `Path.write_text()`,
    `rsync --inplace` and any importer written in Python all do:

    - `dev`/`ino` are unchanged by construction for that writer,
    - `size` is unchanged whenever the edit keeps the length -- a `- [ ]` ->
      `- [x]` checkbox toggle, a date, a same-width typo fix,
    - leaving `mtime_ns`, which carries no more resolution than the
      filesystem stores. Measured over 2,000 consecutive same-size in-place
      rewrites: on an ext4 Docker named volume the mtime moves in whole
      multiples of 1,000,000 ns and 1,730 of the 2,000 rewrites left a
      byte-identical witness; on the container's overlayfs, 1,815 of 2,000.
      On macOS/APFS it is 0 of 2,000, which is why measuring this on a Mac
      says the guard is airtight and measuring it on the platform the
      Dockerfile ships says the opposite.

    Prompt inode reuse defeats `ino` on its own, on the same filesystems: 60
    consecutive external atomic saves of one page took 2 distinct inode
    numbers on both the ext4 volume and overlayfs (60 distinct on APFS), and
    every EVEN-numbered save returned the page to the inode the capture
    witnessed.

    Comparing the CONTENT settles all of them exactly, on any filesystem and
    at any timestamp resolution, and it is strictly less trigger-happy than
    the metadata form as well: an external save that rewrites the page with
    the bytes that were already there changed `ino` and `mtime_ns` and was
    refused, though it had destroyed nothing. The cost is one bounded re-read
    of the live file (see `_live_file_unchanged()`), which the capture has
    already read once anyway. Measured over 201 calls per page size in each of
    three runs, the pre-rename check goes from a median 4.1-5.2us (flat in
    page size, as a `stat()` is) to 20.6-34.2us at 1 KB, 29.2-45.1us at 13 KB
    and 74.3-103.5us at 92 KB -- against a whole `write_page()` call of
    0.64-1.34ms, 0.95-1.67ms and 2.42-3.50ms respectively. The spread is
    machine load, not page size; the share of the call is single-digit
    percent at every size.

    End to end, with the external save injected deterministically at the
    instant after the capture returns -- round 51's own injection point -- 50
    trials per cell, in the shipped container on an ext4 named volume,
    counting an edit that survives in neither the live file nor any version
    as DESTROYED:

        external writer shape                    r51 stat        r52 content
                                                 write  delete   write delete
        atomic save (temp file + rename)          0/50    0/50     0/50  0/50
        in-place, same length, SAME mtime tick   50/50   50/50     0/50  0/50
        in-place, same length, unforced          29/50   23/50     0/50  0/50
        two atomic saves back to back            22/50   17/50     0/50  0/50

    The "unforced" row is the honest one: no `os.utime()`, no contrivance --
    just a program that opens the page and writes a same-length line, which
    is what a checkbox toggle, a date bump or a typo fix looks like from any
    editor that does not save through a temp file.

    Nothing this class does to the live file between the two observations
    changes its content: the capture only ever appends commits to the
    separate `.srcs` file, and new content is written to a temp file under a
    different name. So a mismatch is always somebody else.
    """

    exists: bool
    size: int
    digest: str


#: The witness for "there was no live file to capture" -- no file at the path
#: when the capture looked, or one that something else removed while it was
#: being read. Round 52: this used to be `None`, which `_live_file_unchanged()`
#: answered True for unconditionally, so the pre-rename check was inert on
#: every create. "Nothing was captured" is not "nothing can be destroyed":
#: the honest pre-rename assertion for this case is that the path is STILL
#: empty, and a file that appeared meanwhile is somebody else's page being
#: renamed over. `size`/`digest` are never read for it (`exists` is checked
#: first) and are only filled in so the tuple is well-formed.
_NO_LIVE_FILE = _LiveFileWitness(exists=False, size=0, digest="")


class _CaptureOutcome(NamedTuple):
    """What `_capture_out_of_band_content()` did, plus the witness above.

    A pair rather than the bare status string it used to return (round 51):
    the callers that go on to destroy the live file need to know WHICH file
    they were promised was captured, and the capture is the only place that
    can say -- it is the one that read it.

    `witness` is `_NO_LIVE_FILE` exactly when there was no live file to
    witness: none at the path, or one that vanished mid-capture. Every other
    outcome -- including `status == "unreadable"`, a live file whose bytes
    are not valid UTF-8 and so cannot be committed as a text version -- gets
    a real witness, because those bytes are exactly what the caller is about
    to overwrite or unlink.
    """

    status: str
    witness: _LiveFileWitness


def _live_file_unchanged(path: Path, witness: _LiveFileWitness | None) -> bool:
    """Does `path` still hold the content `witness` recorded?

    Answered by re-reading the file and comparing bytes, not by comparing a
    `stat()` tuple -- see `_LiveFileWitness` for the shapes that defeated the
    metadata form. The read is bounded by the witnessed size (`size + 1`
    bytes, enough to tell "same length" from "longer"), so a live file that
    something else has meanwhile replaced with a huge one cannot make this
    check read it all.

    `True` when there is no witness at all (a caller that captured nothing)
    and when the file is simply gone (an external delete leaves no content
    for a rename to overwrite, and an unlink of it is what the caller wanted
    anyway). `False` when the witness says the path was EMPTY and something
    is there now: nothing was captured, so a rename would destroy that file
    with no history entry to recover it from. Any other `OSError` answers
    `False`: being unable to tell is not a reason to proceed with the
    destructive step, and refusing is the only answer that cannot silently
    lose somebody's edit.

    ON NFS this check is NOT exact, and round 53 measured it rather than
    leaving the question open. Round 52 could only reason about it; the
    module docstring carries the numbers and the A/B. The short version: an
    NFS client's close-to-open revalidation is what makes this re-read see
    another client's write at all, and it is not reliable for an in-place
    rewrite that keeps the file's length -- 32 out of 100 of those on
    `write_page()` and 33 out of 100 on `delete_page()` were invisible for
    the whole call, against 0 out of 100 for the identical harness on the
    same ext4 volume without NFS. Atomic external saves (the common shape:
    temp file + rename) were seen 100/100 either way. Those are round 53's
    numbers for the code that SHIPPED and are not re-measured here (round
    54 has no NFS mount): this paragraph said "24 to 33 out of 100" for a
    round, and 24 and 27 are the A/B arm WITH the `stat()` before the
    `open()` -- the arm the next paragraph says is deliberately not in this
    function. A range whose low end comes from code that does not exist
    reads as a claim about this code and is not one.

    A `stat()` immediately before the open was tried as a one-syscall fix
    for that and is deliberately NOT here. A first, unpaired measurement
    made it look like a complete one (5/50 -> 0/50); an A/B in one container
    over 100 trials per cell put it at 32/100 -> 24/100 and 33/100 ->
    27/100, which is noise and not a fix. The lesson is the reason this
    paragraph exists: on this filesystem the rate swings by a factor of six
    BETWEEN container runs, so any NFS number from a single arm is a
    coincidence.
    """
    if witness is None:
        return True
    try:
        with open(path, "rb") as live_file:
            raw = live_file.read(witness.size + 1)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not witness.exists:
        return False
    return len(raw) == witness.size and _bytes_digest(raw) == witness.digest


class _EmbedBudgetSpent(Exception):  # noqa: N818 -- internal signal, never surfaces
    """Raised inside a scan render when transclusion has used up its budget.

    Raised rather than returned as `None`, and the distinction is the whole
    point. `None` is what the reader gets for a note that cannot be read, and
    the renderer shows it in place -- but the SCAN would then finish the page
    "successfully", missing every reference the note held, and report
    `complete: true`. That is the exact failure the narrowed except in
    `_embed_source_for_scan` exists to prevent, arriving through a different
    door. Raising routes it into the render-failure path instead, so the page
    is honestly marked `unscanned`.
    """


@dataclass(frozen=True)
class _ScanContext:
    """Everything about ONE `orphaned_assets()` scan that a per-page render
    needs but does not itself own -- built once in `orphaned_assets()` and
    threaded through `_render_for_scan()`/`_asset_references_in()`/
    `_note_asset_reference()` as a single object (round 46), replacing an
    8-positional-parameter `_render_for_scan()` signature (`noqa: PLR0913`)
    and a 10-parameter `_asset_references_in()` that each grew one argument
    every time a new scan-wide concern (most recently `alias_index`) needed a
    way in. A future scan-wide addition is now one field here, not one more
    parameter threaded through three signatures.

    `frozen=True` guards against a FIELD being reassigned, not against what
    `embed_source`/`alias_index` close over (a shared `embed_budget` list, an
    `alias_index()` thunk with its own internal check-then-act cache) being
    mutated -- neither is safe to share across concurrent scans. That is not
    a new constraint this object introduces: this app pins a single-worker
    process (docs/SPEC.md), and `orphaned_assets()`'s own page loop that
    builds this context is already, and always was, sequential.

    There is no `asset_paths` field, and there was one (`listed_sorted`,
    round 46) until round 47 found it could never be read: `build_markdown()`
    builds an asset index from `asset_paths` only when `prebuilt_indexes` is
    falsy, and this scan always supplies both indexes as a (truthy) 2-tuple,
    which the recursive embedded-note renders then pass down again. Every
    attachment this scan resolves comes from `asset_index` below. Both the
    per-scan sort it saved and the aliasing hazard its docstring reasoned
    about were therefore about a value the render path could not observe.
    """

    known_paths: list[str]
    embed_source: Callable[[str], str | None]
    alias_index: Callable[[], dict[str, list[str]]]
    page_index: dict[str, list[str]]
    asset_index: dict[str, list[str]]
    identity: dict[tuple[int, int], set[str]]
    listed: set[str]
    listed_by_nfc: dict[str, list[str]]


#: Total content transclusion may pull in across ONE orphan scan. Embedded
#: notes are read by the renderer, not by the scan loop, so they never touched
#: `_MAX_AGGREGATE_SCAN_BYTES` -- and `MAX_EMBED_DEPTH` bounds depth, not
#: breadth, so a host embedding one note twenty times pulls twenty copies and
#: every page doing so multiplies again. A per-PAGE cap does not help: the work
#: is already bounded per page by `_MAX_ORPHAN_RENDER_BYTES` and still scales
#: with the number of pages -- `_MAX_ORPHAN_RENDER_BYTES` weighs a page's OWN
#: bytes and cannot see what its embeds drag in. This is the scan-wide bound.
#:
#: 8MB because the measured corpus transcludes nothing at all, so it is orders
#: of magnitude past any real vault. Deliberately NOT stated as a time limit:
#: the same 8MB costs wildly different amounts depending on what is in it, so
#: this bounds bytes, `_MAX_ORPHAN_EMBED_EXPANSIONS` bounds count, and neither
#: promises a duration.
_MAX_ORPHAN_EMBED_BYTES = 8_000_000

#: How many embeds one page's scan render will expand. The byte budget above
#: cannot see a same-document `![[#Heading]]` -- that form is served from the
#: page already in hand and never reaches the source callable -- and expansion
#: is quadratic in the number of them, so a 21KB page measured 4 seconds and
#: 198MB with the byte budget completely untouched. Counting expansions bounds
#: both shapes with one number. 200 is far past any real page.
#:
#: Measured against pathological same-document repetition, NOT against a
#: legitimate MOC/index page transcluding many DISTINCT notes once each
#: (round 46) -- this number bounds both shapes with one count, but their
#: actual cost is not the same shape: a page repeating ONE note k times is
#: quadratic (what the 4-second/198MB measurement above is FROM), while a
#: page transcluding k DIFFERENT notes once each is linear, closer in cost to
#: k separate page reads. Not yet observed in this wiki's own corpus
#: (docs/SPEC.md §4.10 measured zero transclusion at all), so there is no
#: data yet to say whether 200 is generous or cramped for that second shape.
#: If it turns out to be real, the fix is separating the two shapes into
#: their own counts, not raising this one number for both.
_MAX_ORPHAN_EMBED_EXPANSIONS = 200

#: A page larger than this is not RENDERED during an orphan scan; its
#: references come from the raw-text sweeps alone and it is reported
#: `unscanned`. Rendering is unbounded work driven by page CONTENT --
#: `_MAX_AGGREGATE_SCAN_BYTES` bounds bytes READ, not what those bytes cost --
#: and a 2MB page of pathological markup measured 86 seconds inside an
#: unauthenticated GET. 1MB against a corpus whose largest real page is 92KB:
#: an order of magnitude of headroom over anything genuine, and a twentieth of
#: what the 20MB write cap would otherwise let through. The same page costs the
#: same to VIEW, so this is not a new class of exposure -- only one paid on
#: every scan whether or not anybody opens that page.
_MAX_ORPHAN_RENDER_BYTES = 1_000_000


def _mode(path: Path, *, follow_symlinks: bool = True) -> int:
    """`path`'s `st_mode`, or 0 where there is nothing. Any other error raises.

    Not `Path.exists()`, `is_file()` or `is_dir()`: since Python 3.14 they answer
    `False` for a path this process may not look at. A delete would then record
    a page as deleted while its file is still there.
    """
    try:
        return path.stat(follow_symlinks=follow_symlinks).st_mode
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP):
            return 0
        raise
    except ValueError:  # a name no file can have, such as one with a NUL
        return 0


def _walk_tree(top: Path) -> Iterator[tuple[Path, list[str], list[str]]]:
    """`Path.walk()`, which Python 3.11 does not have. Folder names removed from
    the first list are not entered, and a folder that cannot be listed raises."""
    for folder, dirnames, filenames in os.walk(top, onerror=_reraise_scandir_error):
        yield Path(folder), dirnames, filenames


def _reraise_scandir_error(exc: OSError) -> None:
    """`onerror` for `_walk_tree()`: re-raise, so
    an unlistable directory fails the listing loudly instead of silently
    shrinking it -- EXCEPT for a directory that simply is not there any more.

    Shared by `_list_vault_paths()` and `list_history_paths()` rather than
    copied into each: the two carried byte-identical nested copies, and a
    second copy is how the two answers drift apart.

    The re-raise is the whole point of `onerror` and is covered at length by
    `_list_vault_paths()`'s own comment: `rglob()` swallowed a `scandir()`
    failure and reported fewer paths than exist, so a page under an
    admin-`chmod 000`'d or half-restored subtree went invisible from
    `GET /pages`, the sidebar, `/recent-changes`, backlinks and `/graph`
    while staying perfectly readable by direct path.

    ENOENT/ENOTDIR is the one shape that must NOT become a failure, found
    auditing this in round 50. `os.walk()` `scandir()`s each directory
    AFTER its parent already listed it, so a directory removed inside that
    window raises `FileNotFoundError` -- and this class removes directories
    itself: `_remove_empty_ancestor_directories()` runs on every
    `delete_page()`/`move_page()` of a nested page, and `.srcs` subtrees go
    away out of band (Obsidian, a `git checkout`, a Dropbox/JuiceFS sync --
    cases this module's own docstring treats as first-class). Measured on the
    dev box: 2 threads listing while 3 threads created and deleted
    `folderN/sub/page.md` produced 124 `StorageAccessError` out of 705
    `list_page_paths()` calls (18%), and every listing-backed surface --
    including the sidebar rendered on every HTML page -- answered 500.

    Skipping it is not a new leniency, it is the rule the rest of this class
    already follows: `_safe_exists()` exists to swallow ENOENT, and
    `list_pages()`, `get_link_graph()`, `get_backlinks()`, `orphaned_assets()`
    and `_reconcile_one()` each carry their own comment calling "deleted
    between the snapshot and now" an ordinary race and continuing. It is also
    what `rglob()` did here before round 40, correctly. `StorageAccessError`
    would be the wrong answer besides: its own docstring promises "the path is
    fine, the OS just won't let this process touch it" and "a different
    request input wouldn't avoid it", and the immediately-retried identical
    request succeeds.

    EACCES and everything else still raise -- that is the failure round 40
    added this for, and it is the one this must keep catching.
    """
    if exc.errno in (errno.ENOENT, errno.ENOTDIR):
        return
    raise exc


def _unquote_etag(value: str) -> str:
    """Strips RFC 7232 quoting (and a weak `W/` prefix) from an If-Match value.

    Our own `ETag` responses are now quoted (`"1.0"`), but this keeps
    unquoted input (simpler/older clients, this repo's own earlier tests)
    working too — both compare equal to the plain version string SimpleRCS
    hands back.

    Stripping the `W/` prefix here is correct for `_if_none_match_satisfied`
    (RFC 7232 §3.2 mandates If-None-Match use the WEAK comparison function,
    under which `W/"v"` and `"v"` ARE equivalent) -- but `_if_match_satisfied`
    below must NOT rely on this function alone for its own comparison
    (found auditing this in round 27): see `_is_weak_etag`'s docstring.
    """
    v = value.strip()
    if v.startswith(("W/", "w/")):
        v = v[2:]
    if len(v) >= 2 and v[0] == '"' and v[-1] == '"':
        v = v[1:-1]
    return v


def _is_weak_etag(value: str) -> bool:
    """True if `value` (one raw, still-quoted If-Match candidate) carries
    RFC 7232's weak-validator `W/` prefix.

    Exists so `_if_match_satisfied` below can refuse to let a weak-tagged
    candidate ever satisfy If-Match -- found auditing this in round 27:
    RFC 7232 §3.1 mandates If-Match use the STRONG comparison function
    (§2.3.2), under which "two entity-tags are equivalent if ... both are
    not weak", i.e. a weak validator can NEVER satisfy a strong comparison,
    full stop, regardless of what its unwrapped value equals. This app
    only ever emits strong ETags itself (`response.headers["ETag"] =
    f'"{page.version}"'`, routers/pages.py), but nothing stops a CLIENT
    from sending `If-Match: W/"1.1"` (a weak entity-tag it derived some
    other way, or simply echoed back verbatim from another server's weak
    ETag) -- before this fix, `_if_match_satisfied` reused `_unquote_etag`
    (which strips the `W/` prefix, correct for If-None-Match's WEAK
    comparison, but not for this function) for its own comparison too, so
    a weak-tagged If-Match value was silently treated exactly like a
    strong one whenever its unwrapped value happened to equal
    `current_version` -- allowing a write/delete RFC 7232 says must be
    rejected with 412 to instead silently succeed.
    """
    return value.strip().startswith(("W/", "w/"))


def _split_precondition_parts(value: str) -> list[str]:
    """Splits an If-Match/If-None-Match header value on `,` into
    candidate parts, filtering out blank/whitespace-only FORMATTING
    segments -- but preserving a single, WHOLLY blank value as one real
    candidate, not zero. Shared by `_if_match_satisfied()` and
    `_if_none_match_satisfied()` below.

    Found auditing this in round 37: a blank/whitespace-only segment
    alongside REAL content (a trailing comma -- `If-Match: "9.9",` -- a
    leading comma, or an empty repeated header line via
    `_join_repeated_header`, routers/pages.py) used to survive a bare
    `.split(",")` unfiltered, and `_unquote_etag("")` returns `""`
    unchanged -- a value this app deliberately treats as the LEGITIMATE
    current version of a live page with no `.srcs` history yet (round
    13's own fix). A stray blank segment therefore injected an
    ALWAYS-matching `""` candidate alongside the client's real (and
    possibly non-matching) tag, silently satisfying the WHOLE
    precondition for that exact, realistic page state ("placed directly
    under WIKI_ROOT... synced via Dropbox/JuiceFS", this module's own
    documented first-class case) regardless of what the client's real
    tag said -- reachable from nothing more exotic than a client library
    that `",".join(tags + [""])`s, or simply appends a trailing comma.

    Simply filtering EVERY blank part unconditionally would have broken
    the ALREADY-legitimate round-13 case this exact module already
    tests for (`test_write_page_if_match_exact_empty_etag_succeeds_against_a_live_no_history_page`):
    a client faithfully echoing back a live-no-history page's own real
    `""` ETag sends `If-Match: ""` as a single, deliberate, meaningful
    candidate -- not a formatting artifact -- and that must still match.
    The distinction this function draws: a blank segment is a
    FORMATTING artifact only when at least one OTHER, non-blank part
    exists alongside it; when EVERY part is blank (a lone `""`, or even
    a bare `","` with nothing on either side), there's no real content
    to have been "papering over," so it's preserved as the single
    legitimate blank candidate instead.
    """
    parts = value.split(",")
    non_blank = [part for part in parts if part.strip()]
    return non_blank if non_blank else [""]


def _if_match_satisfied(if_match: str, current_version: str | None) -> bool:
    """Implements RFC 7232 §3.1's If-Match grammar -- `"*" / 1#entity-tag`
    (a bare wildcard, or a comma-separated list of one or more entity
    tags) -- rather than comparing the entire raw header as one literal
    value.

    `*` means "the request succeeds if the resource currently has ANY
    representation": matches whenever `current_version` isn't None,
    regardless of what it actually is. A comma-separated list matches if
    `current_version` equals ANY listed STRONG tag (each unquoted the same
    way a single value already was, via `_unquote_etag` -- a real client
    legitimately sends this shape after racing concurrent edits and being
    willing to overwrite any of several versions it's seen). Found
    auditing this: the code used to treat the whole raw header as one
    literal string, so `If-Match: *` -- which should succeed against any
    existing page -- was instead compared byte-for-byte against the real
    version string and rejected with a 412 it should have passed.

    A weak-tagged (`W/"..."`) candidate is excluded from that comparison
    entirely (`_is_weak_etag`, checked BEFORE unquoting/comparing) -- found
    auditing this in round 27: RFC 7232 §3.1 requires If-Match use the
    STRONG comparison function, under which a weak validator can never
    satisfy the precondition no matter what its unwrapped value equals.
    See `_is_weak_etag`'s own docstring for the full reasoning. This is
    deliberately NOT shared with `_if_none_match_satisfied` below, which
    correctly keeps using weak comparison (via bare `_unquote_etag`,
    unchanged) per RFC 7232 §3.2's opposite requirement for If-None-Match.
    """
    if current_version is None:
        return False
    # Checked as "any comma-split part is a bare '*'", not "the whole raw
    # string equals '*'" -- found auditing this in round 33. Routers/
    # pages.py now collects EVERY repeated `If-Match`/`If-None-Match`
    # header line a client sends (RFC 7230 §3.2.2: repeating a header is
    # legal and semantically identical to one comma-joined line) and
    # joins them with "," before calling this function, so two separate
    # `If-Match: *` lines arrive here as the single string "*,*" -- which
    # the old whole-string `== "*"` check would wrongly reject as a
    # non-wildcard entity-tag list. Splitting first and checking each
    # part keeps this correct regardless of how a semantically-identical
    # wildcard got here (one line, or several).
    # `_split_precondition_parts()` -- found auditing this in round 37,
    # see that function's own docstring for the full reasoning: strips
    # out a blank segment that's a pure FORMATTING artifact (a trailing/
    # leading comma alongside real content) while still preserving a
    # deliberate, single, WHOLLY blank value (round 13's own
    # legitimate `If-Match: ""` echo of a live-no-history page's real
    # `""` ETag) as one real candidate to compare.
    parts = _split_precondition_parts(if_match)
    if any(part.strip() == "*" for part in parts):
        return True
    return any(not _is_weak_etag(part) and _unquote_etag(part) == current_version for part in parts)


def _if_none_match_satisfied(if_none_match: str, current_version: str | None) -> bool:
    """Implements RFC 7232 §3.2's If-None-Match grammar -- the same
    `"*" / 1#entity-tag` shape `_if_match_satisfied` above implements for
    If-Match, just with the pass/fail sense of "matches" inverted (this is
    a precondition for a WRITE, not the GET-returns-304 use §3.2 also
    covers -- that one lives in `routers/assets.py`, which has answered 304
    to If-None-Match/If-Modified-Since on `GET /assets/{path}` since round
    44 and deliberately implements its own weak comparison rather than
    importing these module-private helpers; see `_if_none_match_matches`
    there. Nothing under `/pages` is conditional on GET).

    Returns True if the write may proceed (the precondition is satisfied
    -- the resource's current state does NOT match anything the header
    listed), False if it should be rejected with a 412 (the current state
    DOES match).

    `*` fails (returns False) whenever the resource currently has ANY
    representation (`current_version` isn't None) -- this app's only use
    of this function until round 13, exclusively for create-only
    semantics (`If-None-Match: *` on a PUT means "only create, never
    overwrite"). A comma-separated list of *specific* entity-tags -- valid
    per the same `1#entity-tag` grammar, and usable on any method, not
    just GET -- fails if `current_version` matches ANY listed tag: found
    auditing this in round 13, this shape was never implemented at all.
    Both `write_page()` call sites only ever compared the raw header
    against the literal string `"*"`, so `If-None-Match: "<some-etag>"` on
    a PUT was silently accepted and the write applied unconditionally --
    as if the header were absent -- instead of being rejected with 412
    when the resource's current version actually matched the listed tag,
    the behavior RFC 7232 §3.2 specifies. A narrower gap than the sibling
    If-Match one (typical wiki clients only ever send the wildcard form
    for create-only semantics, which already worked), but a real,
    unimplemented slice of the grammar this code otherwise goes out of
    its way to implement precisely for If-Match.
    """
    if current_version is None:
        return True
    # Same "split first, check each part" fix as `_if_match_satisfied`
    # above, and for the identical reason (round 33) -- see that
    # function's own comment.
    # Same `_split_precondition_parts()` fix as `_if_match_satisfied`
    # above, and for the identical reason (round 37) -- see that shared
    # function's own docstring. A stray blank FORMATTING segment used to
    # inject an always-matching `""` candidate here too, silently
    # satisfying (`not any(...)` -> `True`, write proceeds) an
    # If-None-Match precondition that should have conflicted for a live,
    # no-history page whose real current version genuinely is `""`.
    parts = _split_precondition_parts(if_none_match)
    if any(part.strip() == "*" for part in parts):
        return False
    return not any(_unquote_etag(part) == current_version for part in parts)


def _normalized_expected_version(if_match: str) -> str:
    """Normalizes an `If-Match` header value for display in a
    `PageConflictError`'s `expected_version` field.

    Every OTHER use of an If-Match value in this module (`_if_match_satisfied`)
    already goes through `_unquote_etag` for the comparison -- but the
    `PageConflictError(..., expected_version=if_match, ...)` call sites used
    to pass the raw, still-quoted header value straight through unchanged.
    `moziwiki/errors.py`'s conflict handler serializes that raw value
    verbatim into the 412 JSON response, sitting right next to
    `current_version`, which is always a clean, unquoted version string
    like `"1.1"` -- so the two fields meant to be directly comparable
    ("you expected X, the current version is Y") ended up in different
    formats purely depending on how the client happened to format its own
    header (quoted vs. unquoted, a `W/` weak-validator prefix, etc.) --
    something entirely outside this server's control (found auditing this
    in round 14: `If-Match: "9.9"` produced `expected_version: '"9.9"'`,
    literal embedded quote characters and all).

    A bare `*` wildcard is returned as-is: unlike a specific etag, `*` IS
    itself the literal thing the client expected (any current
    representation), not a value that needs unquoting. A comma-separated
    list of more than one candidate etag (RFC 7232's `1#entity-tag` allows
    this) is also returned as-is, unnormalized: unlike the single-value
    case, there's no one candidate to reduce it to without arbitrarily
    picking one and discarding the others -- returning the raw list is the
    more honest answer, not a remaining gap. Only the common case --
    exactly one specific entity-tag -- gets unquoted to match
    `current_version`'s own plain-string format.

    A single WEAK-tagged candidate (`W/"..."`) is the one exception to
    that unquoting -- found auditing this in round 35. `_unquote_etag`
    unconditionally strips a `W/`/`w/` prefix (correct for
    `_if_none_match_satisfied`'s WEAK comparison, but explicitly documented
    as wrong for `_if_match_satisfied`'s own STRONG comparison -- see
    `_is_weak_etag`'s own docstring, round 27) -- so reusing it here meant
    a weak candidate's `W/` marker silently vanished from the DISPLAYED
    `expected_version` too, even though `_if_match_satisfied` had already
    rejected the request specifically BECAUSE of that marker (a weak
    validator can never satisfy If-Match, regardless of its unwrapped
    value). The round-27 fix corrected the pass/fail decision but never
    touched this sibling display helper, so the bug survived in a
    different form: `If-Match: W/"1.0"` against a page genuinely at
    version `"1.0"` correctly 412s, but the response body used to read
    `{"expected_version": "1.0", "current_version": "1.0"}` -- an
    apparent contradiction (no `X != Y` at all) that discarded the one
    piece of information -- the `W/` prefix -- that actually explains the
    rejection. Preserving it here keeps `expected_version` visibly
    distinct from `current_version` (`'W/"1.0"'` vs `'"1.0"'`), so a
    client (or a human debugging via curl) can see why.
    """
    stripped = if_match.strip()
    if stripped == "*":
        return stripped
    # `_split_precondition_parts()`, not a bare `stripped.split(",")` --
    # found auditing this in round 47, and the same "the fix landed on the
    # decision path and never on this sibling display path" shape as the
    # round-27/35 weak-tag case above. A blank segment alongside real
    # content (`If-Match: "9.9",`, a leading comma, or an empty repeated
    # header line via `_join_repeated_header`) is a FORMATTING artifact,
    # not a candidate -- see that function's own docstring. Splitting
    # bare counted it as one, so `_if_match_satisfied()` correctly saw a
    # single tag and 412'd on it while this helper fell into the
    # "more than one candidate, return the raw list" branch below and
    # reported `expected_version: '"9.9",'` -- quote characters and a
    # stray comma -- next to a plain `current_version: '1.1'`. That is
    # exactly the format mismatch this function exists to prevent.
    parts = _split_precondition_parts(stripped)
    if len(parts) == 1:
        if _is_weak_etag(parts[0]):
            return parts[0].strip()
        return _unquote_etag(parts[0])
    return stripped


def _log_has_corrupted_entry(entries: list[dict]) -> bool:
    """True if ANY entry in a `rcs.log()` result carries the blank-
    author+date corruption signature (see get_history's identical
    inline check, which this factors out).

    get_version() and diff_versions() used to only inspect the metadata
    of the SPECIFIC version(s) a caller asked for, on the assumption
    that an unrelated corrupted entry elsewhere in the history couldn't
    affect a request for a different, uncorrupted-looking version.
    Verified live that assumption is wrong (found auditing this in
    round 19): SimpleRCS reconstructs a given version by applying
    reverse deltas from HEAD, so ONE corrupted delta anywhere in the
    chain -- even one entirely unrelated to the version actually asked
    for -- can silently corrupt `rcs.checkout()`/`rcs.diff()`'s
    reconstruction of an OLDER, otherwise-untouched version too. A
    reproducible example: write v1.0 normally, then a v1.1 write that
    triggers SimpleRCS's own HEAD-detection false-positive bug (see
    write_page's extensive comment) -- write_page() correctly rejects
    that second write, but the corrupted delta is already durably
    persisted (SimpleRCS exposes no "undo last commit"), and a
    subsequent `get_version(path, "1.0")` then silently returns EMPTY
    content for a version whose own metadata (author "alice", a real
    date) looks completely intact. There is no way to tell which
    *other* versions a given corrupted delta does or doesn't affect
    without re-deriving SimpleRCS's own reconstruction logic, so once
    any corrupted entry is found anywhere in the log, the entire
    history is treated as untrustworthy for both methods -- the same
    conservative stance get_history() already takes for listing."""
    return any(not (e.get("author") or e.get("date")) for e in entries)


# Matches a unified-diff hunk header (`@@ -N,M +N,M @@` or the 1-line-hunk
# form `@@ -N +N @@`) NOT already followed by a newline -- used by
# `_fix_missing_hunk_header_newline()` below.
#
# Anchored to the START OF A LINE via `^` + `re.MULTILINE` -- found
# auditing this in round 35. Without the anchor, this regex also matched
# the identical text SHAPE wherever it happened to appear in the MIDDLE
# of an ordinary added/removed/context line -- entirely plausible for a
# wiki whose own content discusses SimpleRCS/diff/unified-diff syntax
# (e.g. a page containing the literal text "Refer to @@ -5,2 +5,2 @@
# syntax"). In that case the unanchored version still matched and
# injected a SPURIOUS `\n` mid-line, splitting one real diff line into
# two -- reintroducing the exact "which lines belong together"
# corruption this whole fix exists to eliminate, just for legitimate
# content instead of a genuine hunk header. A REAL hunk header from
# `difflib` always starts a line (it's never embedded inside another
# line), so anchoring to line-start costs nothing against the case this
# fix actually needs to catch -- as long as "line" means what the diff's
# own producer means by it.
#
# It didn't. `^` + `re.MULTILINE` matches only after `\n`, while
# `SimpleRCS.diff()` builds its line list with `str.splitlines(
# keepends=True)`, which ALSO breaks on `\v`, `\f`, `\x1c`-`\x1e`,
# `\x85`, `\u2028` and `\u2029` (`\r` no longer reaches history --
# `_without_cr` folds it -- but the others do, and nothing rejects them:
# a page containing one is committed verbatim). When a hunk's last line
# ends with one of those, the NEXT hunk's header is a genuine difflib
# hunk header that `^` cannot see, so this fix silently skipped it and
# round 34's defect came straight back for that hunk. The comment above
# used to claim "zero false-negative cost"; found auditing that in round
# 47, and fixed rather than merely re-worded -- the anchor is now
# "start of string, or just after any character `splitlines()` treats as
# a break", which is the same claim the old one was making, correctly.
#
# The round-35 false-positive protection is unchanged by the widening:
# every line difflib emits inside a hunk carries a leading `+`/`-`/` `
# marker, so the character following a break is that marker, never `@`.
# Content can't smuggle a break INTO a line either -- `splitlines()`
# would have split there -- so a `@@ ... @@` sitting immediately after
# one is a real hunk header, not the "Refer to @@ -5,2 +5,2 @@ syntax"
# shape above.
_HUNK_HEADER_WITHOUT_NEWLINE_RE = re.compile(
    r"(?:\A|(?<=[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]))(@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@)(?!\n)"
)


def _fix_missing_hunk_header_newline(diff_text: str) -> str:
    """Works around a real bug in the pinned `simple_rcs` dependency's
    `SimpleRCS.diff()`: it calls `difflib.unified_diff(..., lineterm="")`
    and joins the result with `"".join(...)` -- found auditing this in
    round 34. With `lineterm=""`, `difflib` does NOT append a trailing
    newline to the `@@ -N,M +N,M @@` hunk-header line the way it does for
    the `---`/`+++` file headers (those bake their own `\\n` into the
    `fromfile`/`tofile` strings SimpleRCS passes in) -- so the hunk
    header ends up glued directly onto the very next diff line with ZERO
    separating newline, e.g. `"@@ -1,3 +1,3 @@-# Hello\\n"` instead of the
    well-formed `"@@ -1,3 +1,3 @@\\n-# Hello\\n"`.

    Downstream, `routers/views.py`'s `_diff_pieces()` calls
    `diff_text.splitlines()`, which -- with no `\\n` between them --
    merges the hunk header and the first line of its body into ONE
    string. That merged line still starts with `@@`, so the WHOLE thing
    (header text AND the swallowed content line, including its own
    leading `+`/`-`/` ` marker) gets classified as a single gray,
    uncolored `<span class="diff-hunk">`, never reaching the `+`/`-`
    branches that color it `diff-add`/`diff-del`. If that swallowed first
    line was a REMOVAL, the removed content displays with NO red styling
    at all and no visual distinction from the inert hunk-range
    annotation -- misrepresenting one of the most common real edits
    (changing a page's very first line, e.g. its title) as if nothing
    were removed there. Reproduces on every hunk of a multi-hunk diff,
    not just the first.

    Fixed here, in `diff_versions()` -- not in `_diff_pieces()` --
    since this project's own established pattern is to work around known
    SimpleRCS quirks at the STORAGE layer (see this class's own extensive
    handling of HEAD-detection false positives, corrupted delta blocks,
    etc.), and doing it here fixes both the HTML diff view AND the raw
    `GET /pages/{path}/diff` JSON API in one place, rather than patching
    only whichever caller happens to render it.
    """
    return _HUNK_HEADER_WITHOUT_NEWLINE_RE.sub(r"\1\n", diff_text)


def _with_simple_rcs_eol(content: str) -> str:
    """Applies SimpleRCS's own commit-time EOL policy to `content`.

    `SimpleRCS.commit()` appends a trailing newline to any non-empty text
    it is handed that doesn't already end in one (verified directly
    against the installed simple_rcs package, same as every other
    SimpleRCS-quirk note in this module -- not speculation). So the
    content a caller hands `write_page()` is NOT always the content that
    ends up in history: `"a"` and `"a\\n"` both commit as `"a\\n"`, which
    is exactly why `write_page()` already reads HEAD back via
    `checkout()` after committing rather than trusting its own input.

    `write_page()`'s no-op guard has to compare the caller's input against
    stored HEAD *through* this policy, not raw. Comparing raw reports a
    spurious difference for the single most common no-op shape there is --
    a client that GETs a page whose stored content ends in a newline,
    changes nothing, and PUTs back a body its own editor/JSON layer
    stripped the trailing newline from -- committing a phantom version
    whose diff against its parent is empty.
    """
    return content + "\n" if content and not content.endswith("\n") else content


def _without_cr(content: str) -> str:
    """`content` with every `\\r\\n` and bare `\\r` folded to `\\n`.

    SimpleRCS history is LF-canonical, and has to be: its reverse-delta
    format cannot represent a `\\r` and silently reconstructs the WRONG
    BYTES for every non-HEAD version of any page whose content contains
    one (found auditing this in round 47). `_generate_reverse_delta`
    stores each payload line as `line.decode(...).rstrip("\\n")` -- which
    leaves a trailing `\\r` in place -- and joins the script with `"\\n"`,
    while `_apply_reverse_delta` re-splits it with `str.splitlines()`,
    which ALSO breaks on `\\r`. Measured against the installed package,
    same as every other SimpleRCS-quirk note in this module:

        commit("a\\r\\nb\\r\\nc\\r\\n"); commit("a\\r\\nB\\r\\nc\\r\\n")
        checkout("1.0") -> 'a\\r\\nb\\nc\\r\\n'      # a CR silently dropped
        commit("a\\rb\\nc\\n");     commit("a\\rB\\nc\\n")
        checkout("1.0") -> 'a\\nB\\nc\\n'         # version 1.1's content, as 1.0

    The second shape is the one that decides this. It is not lossy, it is
    WRONG: `get_version()` answers 200 with another version's text, and
    `diff_versions()` builds a diff neither committed version contains.
    No exception is raised anywhere along the way, so none of
    `get_version()`'s three corruption guards and neither of its
    `except` branches ever fires -- a silent wrong answer, which this
    module treats as strictly worse than a loud failure. Both readers
    now refuse such a chain outright instead, and BOTH of them, which is
    round 48: see `_history_predates_the_carriage_return_fold()` for why
    that question is asked of the FILE and not of the reconstruction the
    corruption itself produces.

    So `\\r` is folded on the way INTO history, which makes this whole
    store LF-canonical rather than history alone: `write_page()` already
    writes the `.md` file from HEAD read back after the commit, not from
    its own input, precisely so that disk and history cannot disagree
    (`external_changes()`, `reconcile()` and the capture below all rest
    on that). Folding only one side would have traded a corrupt history
    for a permanently drifted vault, so a page SAVED THROUGH THIS APP
    lands on disk with LF endings even if the caller sent CRLF. A page
    nobody has saved keeps whatever bytes are on disk untouched.

    No client can see the difference on the way out: `read_page()`
    already returns every page through `read_text()`'s default
    universal-newline translation, so CRLF has never reached an API
    consumer as CRLF. What is genuinely given up is the `.md` file's own
    CR bytes on the next save, and history's ability to record them --
    which it never actually had, only appeared to. CRLF stays a
    first-class INPUT, exactly as round 43 decided; it is simply no
    longer a storage format.
    """
    return content.replace("\r\n", "\n").replace("\r", "\n")


#: How much of a `.srcs` `_history_predates_the_carriage_return_fold()` reads
#: at a time. The scan stops at the first `\r` it cannot account for, so this
#: bounds MEMORY, not work -- and the work is already paid by the `rcs.log()`
#: that hands that function its `entries`.
_HISTORY_SCAN_CHUNK_BYTES = 1 << 20


def _history_predates_the_carriage_return_fold(history_path: Path, entries: list[dict]) -> bool:
    """True if this `.srcs` stores a `\\r` in any COMMITTED CONTENT -- i.e.
    it was written before round 47's `_without_cr()` fold, and every version
    it can reconstruct is untrustworthy (see that helper's docstring for the
    measured failure).

    Asked of the FILE, not of a reconstructed version, and that is the whole
    point -- found auditing this in round 48. Round 47 asked
    `if "\\r" in content` of what `checkout()` handed back, but the
    reverse-delta reconstruction is exactly what DESTROYS the `\\r`:
    `_apply_reverse_delta` re-splits the delta script with `splitlines()`,
    which breaks on `\\r` and drops it. Measured on a pre-fold chain
    (`commit("a\\rb\\nc\\n"); commit("a\\rB\\nc\\n")`), that test fired for
    exactly one version -- HEAD, the one SimpleRCS stores verbatim and
    reconstructs CORRECTLY -- while 1.0 came back as `'seed\\nc\\n'`, text
    that was never committed, and 1.1 came back as 1.2's text, both 200. The
    guard refused the only right answer and passed every wrong one. Worse,
    a chain whose pre-fold commits are followed by a post-fold one has no
    `\\r` in HEAD OR in any reconstruction at all (measured: 1.0 and 1.1 of
    `["a\\rb\\nc\\n", "a\\rB\\nc\\n", "a\\nB\\nZ\\n"]` both come back as
    `'a\\nB\\n'`), so nothing downstream of `checkout()` can see this shape.
    The `\\r` is in the file the whole time: SimpleRCS stores HEAD's text
    verbatim and `_generate_reverse_delta` keeps each payload line's
    trailing `\\r`, and `codec.escape()` only doubles `@`, so a content `\\r`
    survives into the bytes on disk 1:1.

    Contamination is a property of the CHAIN, not of one version, so this is
    asked once per call and refuses every version of that page -- the same
    trade `_log_has_corrupted_entry()` already makes for its own signature.

    A `\\r` in a block's METADATA is not this: `message` legitimately accepts
    one (`schemas._has_dangerous_control_character()` allows `\\n`/`\\r`/`\\t`)
    and `rcs.commit(log=...)` stores it unfolded, so a raw scan alone would
    refuse a perfectly good history over a commit message. `entries` --
    which the caller has already read, in full, for its own corruption
    checks -- carries those fields back unescaped, so the CRs they explain
    are subtracted and only an UNACCOUNTED-FOR one counts. (The real vault
    at `wiki_data/` has zero `\\r` bytes across all 114 of its `.srcs`
    files, so nothing there is near this boundary.)
    """
    accounted_for = sum(
        (entry.get(field) or "").count("\r") for entry in entries for field in ("ver", "date", "author", "log")
    )
    stored = 0
    with history_path.open("rb") as handle:
        while chunk := handle.read(_HISTORY_SCAN_CHUNK_BYTES):
            stored += chunk.count(b"\r")
            if stored > accounted_for:
                return True
    return False


def _for_simple_rcs(content: str) -> str:
    """`content` as SimpleRCS will actually store it: LF-canonical
    (`_without_cr`) and carrying SimpleRCS's own trailing newline
    (`_with_simple_rcs_eol`).

    Every commit goes through this, and so does every comparison of a
    caller's input against stored HEAD -- the no-op guards in
    `write_page()` and `_capture_out_of_band_content()`. The two have to
    use the SAME transform or they disagree about whether anything
    changed, which is how a page acquires a version whose diff against
    its parent is empty.
    """
    return _with_simple_rcs_eol(_without_cr(content))


#: The two byte strings simple_rcs before 0.2.0 scanned raw `.srcs` bytes for
#: to locate a block header. Neither was anchored, so either one occurring
#: anywhere INSIDE a block mis-located that block. The version in use checks the
#: block boundary and stores such text correctly, so the refusal built on this
#: tuple can be lifted (docs/SPEC.md section 10.2).
_SRCS_HEAD_MARKERS = ("ver @", "version @")


def _cannot_be_stored_in_srcs(value: str) -> bool:
    """True if committing `value` would leave one of `_SRCS_HEAD_MARKERS`
    loose inside a `.srcs` block, where SimpleRCS's own unanchored
    `rfind` finds it later and mis-locates the block.

    Two separate ways an ordinary sentence becomes a marker, which is why
    this is one predicate and not a search for "@mention":

    - `codec.escape()` doubles every `@` to `@@` on the way in, so a word
      ending in "ver"/"version" immediately before an `@` supplies the
      marker itself: "whoever @admin" is stored as "whoever @@admin",
      which contains "ver @". This is the shape this module has known
      about since round 6, and the only one it knew about until round 56.
    - the block framing is `key @value@;`, so the CLOSING `@;` supplies
      the `@` for free: any line ENDING in "ver "/"version " becomes a
      marker the moment it is the last line of a stored field. There is
      no `@` in the author's text at all.

    And the last line of a stored field is not only the document's own
    last line, which is what makes this per-line and unconditional rather
    than a look at the value's tail. `_generate_reverse_delta()` emits the
    OLD lines of each changed hunk through `line.rstrip("\\n")` and joins
    the script with `"\\n"`, so ANY line of today's content can be the
    final line of a LATER commit's delta.

    Measured against the installed simple_rcs, and the measurement is the
    reason the third point is written down: `"intro\\nthe last word is
    ver \\ntail\\n"` commits clean at 1.0, and a 1.1 that edits THAT line
    commits clean too -- both calls return success -- after which
    `get_history()` and `get_version()` raise for every version of the
    page, permanently. Nothing at commit time can see it coming, which is
    why no post-commit check can be the fix here: `checkout()` and
    `log(limit=1)` on the open handle both answer correctly, because the
    delta carrying the marker is not written until the NEXT commit
    rewrites HEAD.

    Asked of the STORED form (`_for_simple_rcs`), never of the caller's
    raw input. A CRLF page's `"...ver \\r\\n"` line carries no marker as
    the caller sent it and acquires one when the `\\r` is folded --
    measured: that page commits clean twice and bricks the same way.
    """
    return any(marker in line.replace("@", "@@") + "@;" for line in value.split("\n") for marker in _SRCS_HEAD_MARKERS)


def _alias_index_thunk(
    page_content: dict[str, str | None],
    also: Callable[[], list[tuple[str, str]]] | None = None,
) -> Callable[[], dict[str, list[str]]]:
    """A deferred, memoized alias index over already-read page content.

    Shared by `get_backlinks()` and `get_link_graph()` -- both already hold
    every page's text (that wiki-wide read IS their cost model, see
    docs/SPEC.md §4.1), so alias resolution adds no I/O to either. That is
    the opposite of the page-render path, where the same feature is what
    would force a scan -- which is why `markup.AliasIndex` is a thunk
    everywhere rather than a plain dict.

    Deferred and `functools.cache`d rather than built eagerly even here,
    for two separate reasons: the build runs `yaml.safe_load()` once per
    page (via `split_frontmatter`) and is skipped entirely in the common
    case where every link resolves by filename; and memoizing means a page
    with several alias-form links pays for one build rather than one per
    link -- the same once-per-call-not-once-per-link discipline
    `markup.build_target_index` exists to enforce on the path side.

    Pages whose content couldn't be read are skipped: they stay valid
    resolution TARGETS by filename (they're in the path index), there is
    simply no frontmatter available to learn their aliases from.

    `also` supplies pages that aren't in `page_content` at all, and exists
    for exactly one caller: `get_backlinks()` deliberately excludes its own
    TARGET page from `page_content` (it scans the OTHER pages as link
    sources), but the target is precisely the page whose `aliases:` decide
    whether an alias-form link elsewhere points AT it. Without this the
    index has a hole exactly where it matters and alias-form backlinks come
    back empty -- caught by an end-to-end check, not by the unit tests,
    which is why there is now one pinning it. Called inside the cached
    build, so it stays as deferred as everything else here.
    """

    @functools.cache
    def alias_index() -> dict[str, list[str]]:
        pages = [(p, c) for p, c in page_content.items() if c is not None]
        if also is not None:
            pages.extend(also())
        return markup.build_alias_index(pages)

    return alias_index


# The two predicates `_list_vault_paths()` selects with. Written as an exact
# complement pair on purpose: every file the walk finds is a page or an asset,
# never both and never neither, so the page listing and the asset listing can
# never disagree about a file's existence -- only about which of them owns it.
#
# Case-sensitive, matching every other `.md` test in this module. That means a
# `NOTES.MD` counts as an asset, which looks odd read in isolation and is the
# correct behaviour read against the alternative: it is not a page today (no
# listing shows it, no link resolves to it), so the choice is between an
# unreferenced file someone can find and a file nobody can see at all.


def _is_page_filename(filename: str) -> bool:
    return filename.endswith(".md")


def _is_asset_filename(filename: str) -> bool:
    return not _is_page_filename(filename)


def _directory_entry_names(directory: Path) -> list[str]:
    """Every entry name directly inside `directory`, as the filesystem
    actually spells them. One `getdents`, no recursion, no `stat` per entry.

    Module-level, named, and one-purpose ON PURPOSE, not an inlineable
    two-liner -- found auditing this in round 47. It is the ONLY filesystem
    LISTING behind both composition gates (`_check_no_composition_twin()` and
    `_check_no_directory_composition_twin()`, which reach it through
    `_sibling_names_for_composition_check()`; the directory one also does a
    plain `exists()` per ancestor, which needs no seam because a folding
    filesystem answers it correctly on its own). It is the one behaviour the
    pytest suite cannot produce on the machine this project is developed on:
    macOS/APFS folds Unicode composition, so two spellings of
    one name can never both appear in a real listing there, while ext4 (the
    deployment target) preserves them. Substituting this function is what lets
    the primary regression test drive the REAL `write_page()`/`move_page()`,
    with their real locks, their real gate ordering and the real exception, on
    a filesystem that cannot host the state being guarded against. Inline it
    and that guard silently stops guarding on every dev box -- see
    `tests/test_local_storage.py`'s composition-twin tests.

    Deliberately returns names only, with no `entry.is_file()` filter: a
    twin-named DIRECTORY is just as unaddressable as a twin-named file, and
    filtering would make ext4 quietly permit what macOS already refuses via
    `_check_no_directory_collision()`. Returning a plain `list[str]` (rather
    than the `os.DirEntry`s) is what keeps the test double an honest stand-in
    for a listing instead of a mock of the subject.

    Raises whatever `os.scandir` raises, including `FileNotFoundError` for a
    directory that isn't there yet; the caller classifies.
    """
    with os.scandir(directory) as entries:
        return [entry.name for entry in entries]


class LocalFileStorage(WikiStorage):
    def __init__(self, root: Path | str, history_dirname: str = ".srcs") -> None:
        self.root = Path(root)
        self.history_dirname = history_dirname
        # weakref.WeakValueDictionary, not a plain dict: every lock-taking
        # method below calls `with self._lock_for(rel_path):` -- including
        # read_page(), get_history(), etc. -- for a path that may not even
        # exist (a plain dict would then hold that Lock forever; nothing
        # ever `del`s an entry). A regular dict here means the table's size
        # is driven by "how many distinct path strings have ever been
        # requested", not "how many real pages exist" -- unbounded growth
        # from e.g. a scan of 404s (found auditing this: verified directly,
        # 500 lookups of distinct nonexistent pages grew a plain dict to
        # 500 entries that nothing would ever remove). A WeakValueDictionary
        # entry disappears on its own once nothing holds a strong reference
        # to the Lock anymore -- and `with self._lock_for(rel_path):`
        # itself holds exactly that reference for the duration of its
        # block, so a lock in active use is never evicted out from under a
        # waiter, while an unused one is reclaimed automatically instead of
        # accumulating forever. (threading.Lock supports weakref -- checked
        # directly for this Python version rather than assumed.)
        self._locks: weakref.WeakValueDictionary[str, threading.Lock] = weakref.WeakValueDictionary()
        self._locks_guard = threading.Lock()

    # -- path handling --------------------------------------------------

    @staticmethod
    def _check_dir_is_usable(path: Path, label: str) -> None:
        """Raises `StorageMisconfiguredError` if `path` exists but isn't
        usable as a directory root for this class's own storage tree --
        factored out of `_check_root_is_usable()` in round 35 so the
        identical check can also cover `root / history_dirname` (the
        `.srcs` tree) via `_check_history_dir_is_usable()` below, not just
        `root` itself. See those two callers' own docstrings for the full
        reasoning (both the "regular file, not a directory" case and the
        "dangling symlink" case, round 11/34) -- this is purely the shared
        mechanics, generalized to take any `path`/`label` pair.

        Doesn't require `path` to already exist -- a fresh directory that
        doesn't exist *yet* is a normal, supported state for both callers
        (every write path creates `root`/`root / history_dirname` via
        `mkdir(parents=True)` as needed); this only catches "`path` exists
        but is the wrong kind of thing."

        The `_mode()` calls are wrapped in
        `try`/`except OSError` here rather than going through
        `_safe_exists()` (used everywhere else in this class for the
        identical reason): a `PermissionError` here means the check for
        whether `path` itself is usable couldn't even complete -- e.g. an
        ancestor directory losing execute/traverse permission, the same
        "admin-locked-down subtree" scenario this module's own docstring
        already treats as real -- so `StorageMisconfiguredError` (this
        whole deployment is broken) is the right exception, not
        `StorageAccessError` (which is about a specific PAGE path under an
        otherwise-fine root).
        """
        try:
            mode = _mode(path)
            is_dangling_symlink = not mode and stat.S_ISLNK(_mode(path, follow_symlinks=False))
            is_usable = not (mode and not stat.S_ISDIR(mode)) and not is_dangling_symlink
        except OSError as exc:
            logger.error("%s (%s): permission/OS error while checking it: %s", label, path, exc)
            raise StorageMisconfiguredError from exc
        if not is_usable:
            if is_dangling_symlink:
                logger.error("%s (%s) is a symlink whose target does not exist/is not reachable", label, path)
            else:
                logger.error("%s (%s) exists but is not a directory", label, path)
            raise StorageMisconfiguredError
        # Writability -- found auditing this in round 43. Every check
        # above (and every OTHER check this whole method's callers ever
        # ran, going back to round 11/34/35's own dangling-symlink/
        # not-a-directory fixes) only ever confirms `path` EXISTS and IS
        # a directory -- none of them confirm it's actually WRITABLE. A
        # read-only-mounted volume (a real, unprivileged deployment
        # shape -- an accidental `ro` mount option, a container run with
        # a read-only root filesystem and this one path not explicitly
        # carved out as a writable volume, a backup snapshot mounted for
        # inspection) or a directory owned by a different user than the
        # process runs as passes this check (and, before this fix, EVERY
        # check this method ever ran) completely cleanly: `check_usable()`
        # -- called eagerly at process startup specifically so a bad
        # `WIKI_ROOT`/`history_dirname` "fails fast" with a clear
        # deployment-level error instead of a confusing per-request one
        # (see that method's own extensive docstring) -- reported nothing
        # wrong, `/health` returned 200, and every ordinary `GET` request
        # kept succeeding right up until the first `PUT`/`DELETE`, which
        # then failed with `_atomic_write()`'s own `OSError` handling --
        # mapped to a generic `StorageAccessError`/`InvalidPagePathError`
        # blaming the specific PAGE PATH in that one request, not the
        # actual root-cause (the whole deployment's storage is
        # non-writable), exactly the misleading-failure-shape class this
        # method's own `check_usable()` caller already exists to
        # eliminate for every OTHER filesystem misconfiguration. Skipped
        # entirely when `path` doesn't exist yet (the normal, supported
        # first-run state this method's own docstring already documents
        # -- every write path creates it via `mkdir(parents=True)`, and
        # checking WRITABILITY of a path's PARENT instead is a
        # meaningfully different, narrower question this fix doesn't
        # attempt to also answer).
        #
        # `os.access(path, os.W_OK)`, not an actual write attempt --
        # cheap, non-destructive, and the standard POSIX way to ask this
        # question. Documented, accepted limitation: `os.access()` can't
        # detect every possible reason a REAL write might still fail
        # later (a disk that fills up between this check and an actual
        # write, certain network-filesystem/ACL/SELinux edge cases where
        # the permission bits alone don't tell the whole story) -- it's a
        # best-effort EARLY WARNING for the overwhelmingly common case
        # (Unix permission bits denying write access), not an absolute
        # guarantee, the same class of trade-off `_check_dir_is_usable`'s
        # OWN OSError-wrapped `exists()`/`is_dir()` checks already accept
        # (a permission change landing in the narrow window between this
        # check and a later real operation isn't airtight either).
        # `os.X_OK`, not just `os.W_OK` -- found auditing this in round 44.
        # POSIX requires BOTH write AND execute/traverse permission on a
        # directory to create, remove, or rename an entry inside it --
        # `os.W_OK` alone is not sufficient and does not imply `os.X_OK`.
        # A directory missing only the traverse bit (e.g. mode 0600 --
        # write-but-not-execute, an unusual but real misconfiguration, or
        # a more typical case: an ancestor directory in the path losing
        # execute permission after this check's own `path.exists()`/
        # `.is_dir()` calls above already established `path` itself is
        # reachable right now) passed the round-43 fix completely
        # cleanly -- `check_usable()` reported nothing wrong, `/health`
        # returned 200 -- right up until the first real `PUT`/`DELETE`
        # tried to actually create a file under it and got an `OSError`,
        # the exact misleading-failure-shape class the round-43 fix
        # exists to eliminate, just one permission bit short of catching
        # it. Checked together, not as two separate `if`s each raising
        # immediately, so a directory missing BOTH bits gets one clear
        # log line naming both, not just whichever check happened first.
        if mode:
            missing_perms = [
                perm_name
                for perm_flag, perm_name in ((os.W_OK, "writable (W_OK)"), (os.X_OK, "traversable (X_OK)"))
                if not os.access(path, perm_flag)
            ]
            if missing_perms:
                logger.error("%s (%s) exists but is not %s by this process", label, path, " and ".join(missing_perms))
                raise StorageMisconfiguredError

    def _check_root_is_usable(self) -> None:
        """Raises `StorageMisconfiguredError` if `root` exists but isn't a
        directory (`WIKI_ROOT` pointed at a regular file, or a directory
        that was there at startup got replaced by one later), or is a
        DANGLING symlink (round 34 -- see `_check_dir_is_usable`'s own
        docstring for the shared mechanics).

        Doesn't require `root` to already exist -- a fresh `WIKI_ROOT` that
        doesn't exist *yet* is the normal, supported first-run state (every
        write path creates it via `mkdir(parents=True)`); this only catches
        the "root exists but is the wrong kind of thing" case. Found
        auditing this: without this check, a file-shaped `WIKI_ROOT` made
        `list_page_paths()`'s `rglob()` silently return `[]` (a real wiki
        looks "empty" rather than "misconfigured"), and made writes fail
        with an `InvalidPagePathError` that blamed the client-supplied page
        path instead of the actual root problem. Called from
        `_normalize_rel_path()` and `list_page_paths()` -- between the two,
        every public method on this class goes through at least one of
        them, so one check here covers the whole surface. Found auditing
        this in round 11 (the OSError-safety gap) and round 34 (the
        dangling-symlink gap) -- see `_check_dir_is_usable`'s own docstring
        for both mechanics, now shared with `_check_history_dir_is_usable`.
        """
        self._check_dir_is_usable(self.root, "WIKI_ROOT")

    def _check_history_dir_is_usable(self) -> None:
        """Raises `StorageMisconfiguredError` if `root / history_dirname`
        (the `.srcs` tree) exists but isn't usable -- the identical check
        `_check_root_is_usable()` already applies to `root` itself,
        extended here in round 35 to its own, independently-locatable
        `.srcs` sibling.

        Found auditing this: round 34's dangling-symlink fix for `root`
        was never applied to `history_dirname`, even though this module's
        own docstring already treats the `.srcs` tree as a first-class,
        independently-locatable thing ("a hidden directory... mirroring
        root's layout"), and it's a realistic separate mount in exactly
        the deployment shapes this module already documents (a dedicated
        history volume, or a JuiceFS/Dropbox-synced `.srcs` sitting beside
        an otherwise-fine `root`). Without this, a dangling `.srcs`
        symlink (the mount going away after startup) made `_safe_exists()`
        report `False` for every page's history -- `get_history()` silently
        returned `200 []` instead of any indication real history exists
        but is unreachable, `read_page()` silently reported blank version/
        author/date/message for content that genuinely has real metadata
        on disk, and `write_page()` failed with an `InvalidPagePathError`
        (400, blaming the CLIENT's specific page path) for what is
        actually a global deployment problem that would identically break
        every single page in the wiki -- the exact same class of
        misleading failure `_check_root_is_usable()` already prevents for
        `root` itself. Called from the same two entry points
        (`_normalize_rel_path()`/`list_page_paths()`) as
        `_check_root_is_usable()`, immediately after it.
        """
        self._check_dir_is_usable(self.root / self.history_dirname, "history_dirname directory")

    def check_usable(self) -> None:
        """Public entry point for `_check_root_is_usable()`/
        `_check_history_dir_is_usable()` above -- raises
        `StorageMisconfiguredError` if either `root` or `root /
        history_dirname` exists but isn't usable (not a directory, or a
        dangling symlink).

        Intended for EAGER, at-process-startup validation (see
        `main.py`'s own call to this, right after `get_settings()`) --
        found auditing this in round 39: `main.py` already calls
        `get_settings()` eagerly specifically so a bad `WIKI_*` env var
        fails the process at startup instead of letting `/health` report
        200 while the first real page route later 500s with an unhelpful
        traceback (see that call's own extensive comment, and
        `tests/test_main.py`'s regression test for it) -- but
        `get_settings()` only ever validates the STRING form of `root`/
        `history_dirname` (empty, control characters, the SimpleRCS
        path-vs-content heuristic collision, etc.); it never touches the
        filesystem at all. The actual usability checks below were only
        ever invoked LAZILY, from `_normalize_rel_path()`/
        `list_page_paths()` -- i.e. on the FIRST real page-related
        request -- so `WIKI_ROOT` pointing at a plain file instead of a
        directory, or at a dangling symlink (an unmounted backing volume
        going away, a realistic operational event for this module's own
        documented Dropbox/JuiceFS-style mounts -- not a contrived one),
        left the process starting up cleanly and `/health` reporting 200
        the whole time, with every real route failing only once actually
        hit: exactly the failure shape `get_settings()`'s own eager call
        claims to already eliminate, just for a different, filesystem-
        shaped class of misconfiguration it never actually covered.

        Every OTHER public method on this class already goes through
        `_normalize_rel_path()` and/or `list_page_paths()` at least once
        (see those two checks' own docstrings), so calling both here
        covers the exact same surface those lazy call sites do -- this
        isn't a new check, just the existing one moved earlier for
        callers (like `main.py`) that want it to run before the first
        request instead of during it.
        """
        self._check_root_is_usable()
        self._check_history_dir_is_usable()

    def _normalize_rel_path(  # noqa: C901 -- round-36 dangling-symlink guard added a branch
        self,
        path: str,
        *,
        require_md_suffix: bool = True,
    ) -> str:
        """Validates and normalizes a client-supplied path under `root`.

        Rejects anything that isn't a plain, relative path: control
        characters, empty segments, `.`/`..` (traversal), leading-dot
        segments (reserved for `history_dirname`), and segments/paths long
        enough to trip OS-level filename limits. The final `resolve()` +
        `is_relative_to()` check is defense-in-depth against symlink
        escapes on top of the explicit segment checks above -- and its
        result is now also the returned identity (see below), not just an
        escape check.

        Returns the RESOLVED path (relative to `root`), not necessarily
        the literal `path` string -- found auditing this in round 21: an
        ordinary, non-escaping internal symlink (`root/mirror.md ->
        root/notes/foo.md`, both endpoints inside root -- this module's
        own docstring elsewhere explicitly treats this as a normal,
        expected scenario, "an ordinary artifact of many sync tools,
        shared-notes setups, or an admin linking in a shared doc") used to
        have this method return the literal, UN-resolved `rel_path`
        string unchanged -- so "mirror.md" and "notes/foo.md" normalized
        to two different strings even though they're the exact same file.
        Every identity this class derives from that return value --
        `_lock_for()`'s lock-table key, `_history_fs_path()`'s `.srcs`
        file location, `_page_fs_path()`'s live-file location -- then
        silently diverged for the two aliases of one physical page:
        `_lock_for("mirror.md")` and `_lock_for("notes/foo.md")` returned
        two independent `threading.Lock`s (defeating the whole point of
        this class's per-page lock table), each alias accumulated its OWN,
        unrelated `.srcs` history, and `write_page()`'s atomic
        replace-via-rename (`_atomic_write`) doesn't preserve a
        destination that's a symlink -- the first write through either
        alias silently replaced the symlink itself with an independent
        regular file. Two threads writing concurrently through the two
        different alias names could both "succeed" with zero mutual
        exclusion, each permanently and silently diverging from the
        other's version of "the same page" with no error, no
        StorageCorruptionError, no conflict at all -- exactly the class of
        silent, undetected corruption every OTHER defense in this class
        goes out of its way to catch loudly. Resolving to the real,
        canonical path here -- the same `candidate` this method already
        computes for the escape check below, just no longer discarded --
        makes every alias of the same physical file collapse onto the one
        identity every other part of this class already assumes is
        unique, closing the lock/history-duplication/rename hazards all
        at once, for every entry point (not just listing-based scans --
        see `list_page_paths()`'s own companion fix for those).

        `require_md_suffix=False` is used only by `resolve_readable_path()`
        for serving static assets (images, etc.) — everything else about
        the validation is identical (and identically strict) either way.
        """
        self._check_root_is_usable()
        self._check_history_dir_is_usable()
        if not path:
            raise InvalidPagePathError(path, "path is empty")
        # `config._has_control_character()`, not an independent inline
        # copy of the same check -- found auditing this in round 42. This
        # method's own check used to be a hand-duplicated
        # `any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path)`,
        # textually identical to (but never actually SHARED with)
        # `config._has_control_character()`'s own pre-round-42 body --
        # `config.py`'s own docstring even already claimed "the exact
        # same check `_normalize_rel_path()` already applies", describing
        # an intended invariant the code never actually enforced via
        # import. That drift is exactly why this check stayed
        # ASCII-control-only here (missing Unicode NEL/LINE SEPARATOR/
        # PARAGRAPH SEPARATOR and the bidi-override/isolate control block
        # -- see `_has_control_character()`'s own updated docstring) even
        # after nothing about page paths' own "no legitimate reason to
        # contain any of these" requirement differs from `root`/
        # `history_dirname`/`X-Wiki-Author`'s identical requirement.
        # Importing the ONE shared, already-widened function here instead
        # closes the drift at its root: any future widening of the shared
        # policy now automatically applies here too, rather than needing
        # a second, easy-to-forget edit.
        #
        # Catches embedded NUL/LF/etc, PLUS (as of round 42) Unicode
        # line-break and bidi-control codepoints. Multiple independent
        # reasons to reject all of these outright rather than let them
        # fall through to the OS or into rendered HTML: a NUL makes
        # pathlib's resolve()/lstat() raise a bare, unmapped ValueError
        # (surfaces as a 500); a '\n' makes SimpleRCS's own
        # path-vs-raw-content heuristic (it treats any string containing
        # '\n' as literal content, not a path — see SimpleRCS.__init__)
        # silently skip creating the history file; and a bidi-override
        # character (e.g. RIGHT-TO-LEFT OVERRIDE, U+202E) lets a client
        # construct a filename that displays completely differently from
        # its real byte sequence in every bidi-aware surface this app
        # renders it in (`html.escape()` alone, used throughout routers/
        # views.py and its Jinja templates, neutralizes markup injection but does
        # NOT neutralize bidi reordering) -- the well-known "Trojan
        # Source"/CVE-2021-42574 filename-spoofing technique, durable here
        # since there's no page-rename operation and `.srcs` history is
        # never deleted even by `delete_page()`.
        if _has_control_character(path):
            raise InvalidPagePathError(path, "path must not contain control characters")
        # `len(path.encode("utf-8"))`, not `len(path)` -- see
        # `_MAX_PATH_BYTES`'s own docstring (round 42) for the full
        # UTF-8-bytes-vs-code-points reasoning.
        if len(path.encode("utf-8")) > _MAX_PATH_BYTES:
            raise InvalidPagePathError(path, f"path is longer than {_MAX_PATH_BYTES} bytes")
        if require_md_suffix and not path.endswith(".md"):
            raise InvalidPagePathError(path, "page paths must end with .md")

        parts = path.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise InvalidPagePathError(path, "path must not contain empty, '.', or '..' segments")
        if any(part.startswith(".") for part in parts):
            raise InvalidPagePathError(
                path,
                f"path segments must not start with '.' (reserved for {self.history_dirname}/)",
            )
        if any(len(part.encode("utf-8")) > _MAX_SEGMENT_BYTES for part in parts):
            raise InvalidPagePathError(path, f"a path segment exceeds {_MAX_SEGMENT_BYTES} bytes")

        rel_path = "/".join(parts)
        root_resolved = self.root.resolve()
        # Checked BEFORE `resolve()` gets anywhere near this path -- found
        # auditing this in round 36. `Path.resolve(strict=False)` fully
        # resolves a symlink's LEXICAL target even when that target
        # doesn't exist (verified directly: a dangling symlink in either
        # the leaf or a MIDDLE component still gets followed to wherever
        # it lexically points, appending any remaining segments) -- round
        # 21's own alias-canonicalization fix (a few lines below) only
        # ever considered a symlink whose target ALREADY EXISTS (both
        # names refer to the same real, existing content an admin
        # deliberately linked together, so collapsing onto one canonical
        # identity is the correct, intended outcome). It never considered
        # a DANGLING symlink -- a completely realistic artifact (an
        # interrupted Dropbox/JuiceFS sync, an admin typo, a stale link
        # left over from a renamed target) this module's own docstring
        # already treats local-filesystem quirks like this as normal, not
        # requiring an attacker. A brand-new page write through a
        # pre-existing dangling symlink (e.g. `root/newpage.md ->
        # missing-target.md`) used to silently resolve to, and durably
        # commit content under, `missing-target.md` instead -- a path the
        # client never named -- while the literal `newpage.md` symlink
        # stayed dangling forever, with every future read/write/delete of
        # "newpage.md" silently redirected the same way, no error or log
        # anywhere. Checked against every literal PREFIX of the client's
        # own path (not just the leaf), since the dangling link can sit
        # at any ancestor level, not only at the very end.
        literal_prefix = root_resolved
        for part in parts:
            literal_prefix = literal_prefix / part
            try:
                is_dangling = stat.S_ISLNK(_mode(literal_prefix, follow_symlinks=False)) and not _mode(literal_prefix)
            except OSError:
                # Deliberately NOT re-raised as StorageAccessError here --
                # unlike `_safe_exists()`'s own identical-looking guard,
                # this probe is reachable from BOTH page operations (which
                # want a 500 for a permission problem, via `_safe_exists()`
                # elsewhere) AND `resolve_readable_path()` for asset
                # serving (`routers/assets.py`), which deliberately masks
                # ANY OS-level failure as a 404 instead -- "don't hand out
                # an existence oracle" for a permission-denied path
                # (round 9's own established reasoning, see that route's
                # own comment). This method has no way to know which
                # context called it, so it can't pick the "right" mapped
                # error itself. Silently treating "can't tell if this is
                # dangling" as "assume it isn't" and moving on is safe:
                # if there's a REAL permission problem here, the very next
                # thing that touches this exact path -- `_safe_exists()`
                # for page operations, or the asset route's own try/except
                # around `file_path.is_file()` -- hits the SAME OSError
                # again immediately after, and maps it exactly the way
                # that context already, correctly, does today.
                continue
            if is_dangling:
                raise InvalidPagePathError(
                    path,
                    "path passes through a broken (dangling) symlink -- its target does not exist",
                )
        candidate = (root_resolved / rel_path).resolve()
        if not candidate.is_relative_to(root_resolved):
            raise InvalidPagePathError(path, "path escapes the wiki root")
        # `candidate`'s OWN relative path, not the literal `rel_path`
        # string above -- see this method's own docstring for why. A
        # no-op for the overwhelmingly common case (no symlink anywhere
        # in `path`): `resolve()` on a not-yet-existing tail (a brand-new
        # page) only normalizes lexically without touching the
        # filesystem, so `candidate` already equals `root_resolved /
        # rel_path` exactly, byte for byte -- this recomputation only
        # ever actually changes anything when an existing symlink
        # somewhere in the path was just resolved through.
        resolved_rel_path = candidate.relative_to(root_resolved).as_posix()
        # Re-applies the SAME reserved-namespace check the literal `parts`
        # above were already checked against (line ~412), this time
        # against the RESOLVED identity -- found auditing this in round
        # 28, a critical gap in round 21's own alias-canonicalization fix.
        # That fix made this method return the resolved identity instead
        # of the literal client-supplied string specifically so a
        # non-escaping internal symlink collapses onto one canonical
        # identity -- but it never re-ran the dot-segment/reserved-
        # namespace check against THAT resolved identity, only against
        # the ORIGINAL literal string. A symlink such as
        # `root/shortcut.md -> root/.srcs/other.md.srcs` (an "ordinary
        # artifact of many sync tools, shared-notes setups, or an admin
        # linking in a shared doc" -- this exact same docstring's own
        # framing, just never considered for a link landing INSIDE the
        # reserved directory rather than another ordinary page) resolves
        # to `.srcs/other.md.srcs` -- a string that would have been
        # rejected outright had the client supplied it literally -- and
        # every single-page operation built on this method's return value
        # (read_page, write_page, delete_page, get_history, get_version,
        # diff_versions, resolve_readable_path) then silently operated on
        # `other.md`'s REAL, raw SimpleRCS history file instead: verified
        # directly, `read_page('shortcut.md')` returned `other.md`'s
        # entire raw delta-log (every historical version's full content,
        # author, date, and commit message) served as if it were
        # `shortcut.md`'s own content -- and `write_page('shortcut.md',
        # ...)` took `self._lock_for('.srcs/other.md.srcs')`, a lock
        # entirely independent from `self._lock_for('other.md')` (the one
        # every legitimate operation on `other.md` actually uses),
        # completely bypassing this class's own per-page mutual-exclusion
        # guarantee for the victim page.
        if any(part.startswith(".") for part in resolved_rel_path.split("/")):
            raise InvalidPagePathError(
                path,
                f"path resolves (via a symlink) into the reserved {self.history_dirname}/ namespace",
            )
        # The control-character and length checks get the same treatment,
        # and for the same reason -- found auditing this in round 47.
        # Round 28 re-applied the reserved-namespace check to the resolved
        # identity but left these three applied only to the literal
        # client-supplied string, so an ordinary NON-escaping internal
        # symlink -- this docstring's own "artifact of many sync tools,
        # shared-notes setups, or an admin linking in a shared doc" --
        # whose TARGET filename carries a control character laundered that
        # character into the identity every downstream path is built from.
        # `_history_fs_path()` then yields a string containing `\n`, and
        # `SimpleRCS.__init__` treats any non-existent string containing a
        # newline as literal RCS CONTENT rather than a path: no `.srcs`
        # file is ever created (so `get_history()` stays `[]` forever and
        # every If-Match/If-None-Match on that page is inert), and
        # `rcs.commit()`'s return value -- set verbatim into the public
        # `ETag` header and the JSON `version` field -- comes back
        # carrying the server's absolute filesystem path and raw internal
        # RCS block text, with an embedded newline inside an HTTP header
        # value. That is the disclosure `_has_control_character`'s own
        # docstring describes, which claims this method already guards
        # the page-path side; it guarded the literal path, not the
        # resolved one. The dot-segment check needs no counterpart here:
        # `resolve()` cannot leave a `.` or `..` segment behind, and
        # `relative_to().as_posix()` cannot produce an empty one.
        if _has_control_character(resolved_rel_path):
            raise InvalidPagePathError(
                path,
                "path resolves (via a symlink) onto a name containing control characters",
            )
        if len(resolved_rel_path.encode("utf-8")) > _MAX_PATH_BYTES:
            raise InvalidPagePathError(
                path,
                f"path resolves (via a symlink) to more than {_MAX_PATH_BYTES} bytes",
            )
        if any(len(part.encode("utf-8")) > _MAX_SEGMENT_BYTES for part in resolved_rel_path.split("/")):
            raise InvalidPagePathError(
                path,
                f"path resolves (via a symlink) onto a segment exceeding {_MAX_SEGMENT_BYTES} bytes",
            )
        return resolved_rel_path

    def _page_fs_path(self, rel_path: str) -> Path:
        return self.root / rel_path

    def _history_fs_path(self, rel_path: str) -> Path:
        return self.root / self.history_dirname / f"{rel_path}{_HISTORY_SUFFIX}"

    def _open_history(self, history_path: Path) -> SimpleRCS:
        """The one place a history file is opened; `RcsFileStorage` opens its own format here."""
        return SimpleRCS(str(history_path))

    def _history_is_unreadable(self, history_path: Path, entries: list[dict]) -> bool:
        return _history_predates_the_carriage_return_fold(history_path, entries)

    def _lock_for(self, rel_path: str) -> threading.Lock:
        # Keyed on the NFC-normalized path, not the raw `rel_path` string
        # itself -- `rel_path` stays whatever composition the caller/
        # on-disk filename actually is (this class deliberately never
        # silently rewrites path composition wholesale -- see
        # markup.resolve_target_path's own docstring on why NFC/NFD
        # aliasing is treated as "just a bug, not a design choice", unlike
        # the deliberately-deferred case-insensitive-filesystem question,
        # GPC-191). Round 47 added the other half of that: this class no
        # longer silently rewrites composition, but it no longer CREATES two
        # compositions of one name in one directory either -- see
        # `_check_no_composition_twin()`. This comment used to read as though
        # nothing anywhere prevented that pair from being created; the lock
        # folding below is still not what prevents it, but something now
        # does. But the LOCK this method hands out has to key on
        # Unicode-canonical equivalence, not raw string equality: on a
        # normalization-folding filesystem (macOS's default APFS, various
        # network/cloud-sync mounts), two Unicode-canonically-equivalent
        # but differently-composed strings for the same visible page name
        # (precomposed "e"+acute vs. "e" + a combining acute accent --
        # routinely produced by different IME/OS/keyboard layers, a real
        # concern for this wiki's actual Korean content, not a contrived
        # one) address the exact same underlying file at the OS level, yet
        # used to produce two different dict keys here -- and therefore
        # two entirely independent `threading.Lock` objects -- silently
        # defeating the very serialization this method exists to provide
        # (found auditing this in round 16: two concurrent writes to the
        # page differing only in which Unicode composition the client
        # happened to send would run their non-atomic SimpleRCS .srcs
        # commits fully unserialized against each other, risking exactly
        # the torn/corrupted history this per-page lock table's own
        # module-docstring section says it exists to prevent).
        key = unicodedata.normalize("NFC", rel_path)
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    @contextlib.contextmanager
    def _locked_for_write(self, rel_path: str):
        """`write_page()`'s own lock acquisition -- holds not just
        `_lock_for(rel_path)` but ALSO `_lock_for()` for every ANCESTOR
        prefix of `rel_path` (e.g. for `"foo.md/bar.md"`, both `"foo.md"`
        and `"foo.md/bar.md"`), all for the duration of the call.

        Found auditing this in round 34: round 33's own
        `_check_no_directory_collision()` closed the SEQUENTIAL version
        of the cross-page directory-name collision bug (writing
        `foo.md/bar.md` after `foo.md` already exists, or vice versa) by
        checking up front, before `SimpleRCS` is ever opened -- but that
        check has no mutual exclusion with a write to the OTHER,
        colliding path, because `foo.md` and `foo.md/bar.md` are two
        different `rel_path` identities with two entirely independent
        `_lock_for()` locks (this class's whole per-page locking scheme
        is deliberately per-`rel_path` only -- see `_lock_for`'s own
        docstring). Two concurrent writers to `foo.md` and
        `foo.md/bar.md` can both pass `_check_no_directory_collision()`
        before either has touched disk, then both durably commit real
        SimpleRCS history before either one's live-tree write discovers
        the collision -- reproduced with near-100% reliability under
        ordinary two-thread concurrency (FastAPI runs this class's sync
        methods in a real threadpool, so this is a genuine, reachable
        race, not a theoretical one), leaving the losing write's history
        permanently orphaned (readable forever via `GET .../history`,
        with no live page and no way to ever create one at that path
        again).

        Locking every ancestor PREFIX too -- not just `rel_path` itself
        -- means any two paths that could ever collide (sharing a
        directory-prefix relationship at ANY depth, not just the
        immediate parent) always contend on their shortest SHARED
        prefix's lock, serializing them against each other regardless of
        which one a given thread happens to reach first. Acquired
        shortest-prefix-first (the same order every caller uses, since
        this is the only place that acquires more than one of these
        locks at once) -- deadlock-free by construction: two writers
        sharing a prefix always attempt to acquire THAT shared lock
        first (never a longer, writer-specific one out of order), so
        contention can only ever resolve at the single shortest common
        prefix, never form a cycle.

        Real, accepted tradeoff (POC scope): this also serializes writes
        to unrelated SIBLING pages under a shared parent directory (e.g.
        `notes/foo.md` and `notes/bar.md` now both momentarily contend on
        a `"notes"` prefix lock, despite never actually colliding) --
        strictly coarser than the previous single-page-only locking, in
        exchange for the correctness guarantee above. Given this
        project's own POC-scope, small-team-wiki framing (module
        docstring), that tradeoff is judged worth it here; a busier
        deployment might want a more surgical fix (e.g. only escalating
        to the wider lock once `_check_no_directory_collision()` itself
        finds a live candidate to worry about).
        """
        with self._locked_for_write_all(rel_path):
            yield

    @contextlib.contextmanager
    def _locked_for_write_all(self, *rel_paths: str):
        """`_locked_for_write()` for SEVERAL paths at once, held together.

        `move_page()` needs this: it mutates two paths, and taking the two
        single-path acquisitions one inside the other would deadlock
        outright. `_locked_for_write()`'s freedom from deadlock rests
        entirely on it being the ONLY place that acquires more than one of
        these locks (see its own docstring), and nesting it inside itself
        breaks exactly that -- one thread moving `A -> B` while another
        moves `B -> A` takes A-then-B and B-then-A, which is the textbook
        cycle. There is nothing subtle to get right afterwards; there is
        only not creating the cycle in the first place.

        So this is now the single acquisition point, and it takes the
        union of every path's prefixes in ONE globally sorted pass. Sorting
        is what removes the cycle: every thread that wants any two of these
        locks attempts them in the same order, so contention always
        resolves at whichever lock sorts first rather than forming a ring.

        Sorted order is also exactly what `_locked_for_write()` already
        did, which is why routing it through here changes nothing for it: a
        single path's prefixes are each a string prefix of the next
        (`"a"`, `"a/b"`, `"a/b/c"`), and a proper string prefix always
        sorts before what extends it -- so "shortest prefix first" and
        "lexicographically sorted" are the same sequence, not two orders
        that happen to agree on the cases tested so far.

        Deduplicated because two paths under one directory share prefixes
        (`a/x.md` and `a/y.md` both want `"a"`), and `_lock_for()` hands
        back the same non-reentrant `threading.Lock` object for a given
        prefix -- taking it twice in one thread is a guaranteed self-
        deadlock, not a slow path.

        Both the dedup and the sort key are the NFC-normalized prefix --
        found auditing this in round 47. `_lock_for()` keys its table on
        `unicodedata.normalize("NFC", ...)` (round 16, so that two
        compositions of one page name share one lock), so deduplicating
        the RAW strings deduplicated the wrong thing: two prefixes that
        are distinct strings but Unicode-canonically equivalent both
        survived the `set()` and then resolved to the SAME `Lock`, which
        `ExitStack` acquired twice in one thread -- exactly the self-
        deadlock the paragraph above calls impossible. `move_page()`'s
        `source == dest` guard is raw string equality and does not stop
        it either, and the thread is already holding the shared directory
        prefix when it blocks, so every later write under that directory
        hangs forever too. The sort key has to be the same function for
        the same reason: the ordering argument above needs a total order
        on LOCK IDENTITY, and NFC is not order-preserving (raw
        "e"+combining-acute sorts before "f", its NFC form after), so
        sorting raw strings let two concurrent moves take one pair of
        locks in opposite orders. Normalizing each prefix independently
        is equivalent to normalizing the joined path: "/" is a starter
        that composes with nothing on either side, so it is a
        normalization boundary, and "shortest prefix first" still equals
        "sorted" after the transform.
        """
        prefixes: set[str] = set()
        for rel_path in rel_paths:
            parts = Path(rel_path).parts
            prefixes.update(unicodedata.normalize("NFC", "/".join(parts[:i])) for i in range(1, len(parts) + 1))
        with contextlib.ExitStack() as stack:
            for prefix in sorted(prefixes):
                stack.enter_context(self._lock_for(prefix))
            yield

    @staticmethod
    def _safe_exists(fs_path: Path, rel_path: str) -> bool:
        """Whether `fs_path` is a file, with the OS errors `_mode()` can
        still raise turned into a clear, mapped `StorageAccessError`
        instead of an unhandled crash.

        `_mode()` only swallows OSErrors shaped like
        "doesn't exist" (ENOENT/ENOTDIR/EBADF/ELOOP) -- it re-raises
        everything else, including `PermissionError` (EACCES) from a
        containing directory with restrictive permissions. A realistic
        scenario, not a contrived one: this module's own docstring above
        frames a Dropbox/JuiceFS-synced or admin-locked-down subtree under
        `WIKI_ROOT` as a normal, supported case. Found auditing this in
        round 10: round 9 already fixed the identical gap one router over,
        in `routers/assets.py`'s asset-serving route -- every method below
        that looks for a page/history path goes
        through this instead of calling `_mode()` directly, so that fix now
        covers the core storage methods too, not just asset serving.

        `.is_file()`, not the bare `.exists()` this originally shipped
        with: every caller of this method (page_path, history_path) is
        expected to be a regular file when it "exists" at all, but plain
        `.exists()` is also true for a *directory* occupying that exact
        path -- a real, reachable case, not contrived: writing a nested
        page like "foo.md/bar.md" creates real directories via
        `mkdir(parents=True)` along the way, and if a *sibling* page
        "foo.md" is written first (or attempted after), the "foo.md"
        segment is a directory, not a file. Before this fix, `_safe_exists`
        reported such a path as "exists" (true), and every downstream
        caller that then unconditionally calls `.read_text()` on it once
        this returns True -- read_page(), write_page()'s seed-before-write
        read, delete_page()'s equivalent seed read -- crashed with an
        unhandled `IsADirectoryError` (an `OSError` subclass this method
        was never given the chance to catch, since it never even ran
        `is_file()` on that path before). Treating a directory the same as
        "this page doesn't exist" here is not just crash-avoidance, it's
        the semantically correct answer: from a page-storage point of
        view, there IS no page at that path (found auditing this in
        round 13).
        """
        try:
            return stat.S_ISREG(_mode(fs_path))
        except OSError as exc:
            logger.error("Permission/OS error checking %r: %s", rel_path, exc)
            raise StorageAccessError(rel_path) from exc

    def _remove_empty_ancestor_directories(self, start: Path, *, stop_at: Path | None = None) -> None:
        """Best-effort cleanup, called after `delete_page()` unlinks a
        nested page's live `.md` file and after `move_page()` renames one
        away (round 47 -- the same directory is emptied the same way, and
        only `delete_page()` was undoing it): removes `start` (the
        departed page's own parent directory) and any FURTHER-UP ancestor
        directories that are also now empty, stopping at the first
        non-empty one or at `stop_at` itself (never removed), which
        defaults to `self.root`.

        `stop_at` exists for the HISTORY tree, whose floor is
        `<root>/<history_dirname>` rather than `<root>`: round 50 found
        `_remove_stray_zero_commit_history_file()` needing exactly this
        walk-up over the directory chain SimpleRCS's constructor made it
        create. `.srcs` itself is a fixture of the vault, not debris, so it
        is the floor there for the same reason `self.root` is here.

        Found auditing this in round 35: `write_page()`'s own directory
        creation (`page_path.parent.mkdir(parents=True, exist_ok=True)`)
        creates real, on-disk directories for a nested page path, but
        `delete_page()` never undid that -- it only ever unlinked the
        live `.md` file, leaving the (now possibly empty) parent
        directory behind FOREVER, since nothing else in this class ever
        calls `rmdir()`. Concretely: `write_page("foo.md/bar.md", ...)`
        creates a real directory `root/foo.md/`; `delete_page(
        "foo.md/bar.md", ...)` correctly tombstones its history and
        unlinks `bar.md`, but used to leave `root/foo.md/` sitting there,
        empty, permanently -- so a subsequent `write_page("foo.md", ...)`
        (an ordinary top-level page at the exact name that used to be a
        directory prefix, something a user has every reason to expect
        works once the only page nested under it is gone) was
        PERMANENTLY rejected by `_check_no_directory_collision()`'s
        reverse-collision check (`page_path.is_dir()` was still `True`
        purely because of the stray empty directory), with a misleading
        error message claiming a page is nested there when the wiki has
        no such page -- and no API-level way to recover; an operator had
        to manually shell in and `rmdir` the stray directory.

        Best-effort and silent on ANY failure -- directory not empty
        (correctly stops there: other pages still need that directory,
        e.g. a sibling `foo.md/baz.md`), permission denied, or a
        concurrent write racing to recreate/repopulate it. This cleanup
        is a nice-to-have, not a correctness-critical step: the caller's
        own success (`delete_page()`'s tombstone commit + live-file unlink,
        `move_page()`'s two renames + its own tombstone) is already fully
        durable by the time this runs, so a failure here must never turn an
        already-successful delete or move into a reported failure.
        """
        floor = self.root if stop_at is None else stop_at
        current = start
        while current != floor:
            try:
                current.rmdir()
            except OSError:
                return
            current = current.parent

    @staticmethod
    def _refuse_if_folder_takes_no_writes(page_path: Path, rel_path: str) -> None:
        """Before the history is written, because a commit cannot be undone.

        `os.access()` does not see every reason a write can fail, so the
        handling after the commit stays."""
        folder = page_path.parent
        while not _mode(folder):
            folder = folder.parent
        if not os.access(folder, os.W_OK | os.X_OK):
            logger.error("%s cannot be written: this process may not write to %s", rel_path, folder)
            raise InvalidPagePathError(rel_path, "filesystem rejected this path (see server logs)")

    def _check_no_directory_collision(self, rel_path: str, page_path: Path, *, caller: str) -> None:
        """Refuses a write whose LIVE path collides, in either direction,
        with an unrelated page already using part of that same path as a
        directory prefix -- called as early as possible in `write_page()`,
        `move_page()` and `_reconcile_one()`, before `SimpleRCS` is ever
        opened or anything is ever committed.

        `caller` names which of those three is asking, and exists only for
        the OSError log line below -- found auditing this in round 47: that
        line hardcoded `"write_page:"`, so a permission/OS failure during a
        `POST /reconcile` sweep or a `POST /pages/{path}/move` was recorded
        as a `write_page` failure on a path nobody PUT. The client-facing
        message deliberately omits `str(exc)` (it carries the real absolute
        filesystem path), which makes the log the only diagnostic these
        paths have, so the label is load-bearing rather than cosmetic.
        Same parameter, for the same reason, as
        `_capture_out_of_band_content()`'s own.

        Found auditing this in round 33: `foo.md` and `foo.md/bar.md` are
        two different `rel_path` identities with two independent,
        unsynchronized per-page locks (`_lock_for()`), so nothing already
        serializes this pair -- and the `.srcs` HISTORY tree, despite
        mirroring the live tree's directory structure, never actually
        collides for this exact pair even when the LIVE tree does: it
        uses a flat `.srcs` SUFFIX per page (`_history_fs_path()`), so
        `foo.md`'s own history file is `.srcs/foo.md.srcs` -- a
        completely different name from the DIRECTORY `.srcs/foo.md/` that
        `foo.md/bar.md`'s own history file would need, which is what lets
        `SimpleRCS(...)`, `rcs.log()`, every precondition check, and
        `rcs.commit()` all sail through and durably commit a real history
        entry -- before the LIVE tree's own collision is discovered
        several lines later, purely as a side effect of `page_path.parent
        .mkdir()`/`_atomic_write()` failing with an `OSError` the
        existing handler there maps to a 400. That 400 gives the client
        zero indication the write was, in fact, already durably persisted
        to a (permanently unwritable, but permanently READABLE via GET
        .../history and .../versions/N) phantom history -- and every
        naive client retry of that "please retry" 400 appends yet another
        real commit before failing again, unbounded.

        Checks both directions a collision can take:
        - Forward (`foo.md` already exists, this write is `foo.md/bar.md`):
          some ancestor directory `page_path` needs to pass through
          already exists as a plain FILE, not a directory -- creating it
          as a directory is therefore impossible.
        - Reverse (`foo.md/bar.md` already exists, this write is
          `foo.md`): `page_path` itself already exists as a DIRECTORY (a
          real directory `mkdir(parents=True)` created while writing the
          nested page), not available to become a plain file.

        Deliberately checks the LIVE tree only, walking `rel_path`'s own
        segments relative to `self.root` -- not `self.root` itself or
        anything above it, which is out of this class's scope and may be
        a real, unrelated directory tree the process doesn't own.
        """
        rel_parts = Path(rel_path).parts
        try:
            for i in range(1, len(rel_parts)):
                ancestor = self.root.joinpath(*rel_parts[:i])
                if (mode := _mode(ancestor)) and not stat.S_ISDIR(mode):
                    raise InvalidPagePathError(
                        rel_path,
                        f"path collides with an existing page at {'/'.join(rel_parts[:i])!r} "
                        "(used here as a directory prefix)",
                    )
            if stat.S_ISDIR(_mode(page_path)):
                raise InvalidPagePathError(
                    rel_path,
                    f"path collides with another page nested underneath it (e.g. {rel_path}/some-other-page.md)",
                )
        except OSError as exc:
            logger.error("%s: permission/OS error checking for a directory collision on %r: %s", caller, rel_path, exc)
            raise StorageAccessError(rel_path) from exc

    def _check_no_composition_twin(
        self,
        rel_path: str,
        page_path: Path,
        *,
        caller: str,
        operation: str = "create",
        allow: str | None = None,
    ) -> None:
        """Refuses a write that would CREATE a second, canonically-equivalent
        spelling of one visible name in a single directory -- found auditing
        this in round 47. Sibling of the two collision gates around it, called
        from the same places, under the same locks, and (for the same reason)
        before `SimpleRCS` is ever opened.

        `caller` is the same load-bearing log label
        `_check_no_directory_collision()` and `_capture_out_of_band_content()`
        carry: the client-facing message deliberately omits `str(exc)`, which
        makes the log line the only diagnostic an OS-level failure here has.
        `operation` is separate from it on purpose -- it picks the VERB the
        client-facing message uses ("create" vs "move to"), which is a
        different question from which method to blame in a log, and deriving
        one from the other would silently mis-word the message the first time
        a third call site appears.

        WHAT IT PREVENTS. On a composition-PRESERVING filesystem -- ext4, i.e.
        the deployment target; measured in this project's own container --
        the precomposed and Jamo-decomposed spellings of "회의.md" are two
        distinct directory entries, so `write_page()` and `move_page()` would
        create two pages nothing can tell apart: not a reader, not a listing,
        and not `[[wikilink]]` resolution, which folds to NFC and therefore
        has exactly ONE key for the pair. Round 47 settled that once the pair
        exists no spelling addresses either one -- which is why
        `markup.shortest_link_target()` returns the full path rather than
        raising, and why `ambiguous_targets()` can only REPORT the state. This
        is the other half of that conclusion: stop the state where it is
        created, not where it is observed. `ambiguous_targets()` stays, and
        stays necessary -- see WHAT IT DOES NOT PREVENT below.

        WHY NFC, THE SAME FOLD `_lock_for()` USES. Not a coincidence to be
        tidied up later: it is what makes this check race-free rather than a
        TOCTOU. `_lock_for()` keys its table on `normalize("NFC", rel_path)`
        (round 16) and `_locked_for_write_all()` folds every prefix the same
        way (round 47), so two threads racing `write_page(NFD)` against
        `write_page(NFC)` contend on ONE non-reentrant lock and the loser sees
        the winner's file in the listing below. Folding by any other rule than
        the lock's would let a twin pair share a lock and go undetected, or be
        detected without being serialized.

        WHY IT IS ONLY EVER REACHED ON A CREATE. `write_page()` calls this in
        the `else:` of its `page_exists_live` branch and `move_page()` calls
        it after `_safe_exists(dest_page, dest)` already came back False -- the
        same atomic, under-the-lock existence checks the precondition logic
        uses, never a second probe a caller could race. Three things fall out
        of that single condition at once: a vault that ALREADY contains twins
        (written by Obsidian on a Mac, arriving via Dropbox/JuiceFS sync, or
        predating this gate -- all first-class scenarios per this module's own
        docstring) stays fully writable, because every write to a page that is
        already there is an update and never reaches this method; the check
        costs nothing on the hot read-then-write path; and on a FOLDING
        filesystem it is a provable no-op, since the second spelling is never
        a create there in the first place.

        THE FAST PATH IS NOT `name.isascii()`, and the difference is not
        pedantry -- see `_ASCII_WITH_A_NON_ASCII_TWIN`'s own comment for the
        enumeration. The fast path itself now LIVES in
        `_sibling_names_for_composition_check()`, shared with the directory
        gate; this paragraph stays here because it is the reasoning behind it,
        and the reasoning is what a reader of this method needs. Two other
        gates that look plausible and are NOT sound, both measured against
        `unicodedata` rather than reasoned about:
        skipping when `name` is already NFC-normalized skips the COMMON case
        (the client sends NFC and the NFD spelling is the one on disk); and
        skipping when it is normalized under BOTH forms and carries no
        combining mark still misses 1026 codepoints whose NFC form passes that
        test -- every singleton decomposition, e.g. U+2126 OHM SIGN vs U+03A9
        GREEK CAPITAL LETTER OMEGA. So a non-ASCII name always scans. For this
        wiki's actual Korean content that is every create anyway: a precomposed
        Hangul syllable decomposes and Jamo compose, so a Korean name is
        invariant under neither form and no gate could ever skip it.

        SCOPE IS ONE DIRECTORY -- one `scandir` of the destination's own
        parent, never a vault walk (AGENTS.md's "no persisted index" convention
        already accepts far more than this per request: `list_pages()` and
        `get_backlinks()` each scan every page in the vault). Same-directory is
        also the exact scope of the problem: two identical-looking names in
        DIFFERENT directories are the ordinary GPC-185 folder tie this wiki
        deliberately tolerates and reports, not a state nothing can address.

        WHAT IT DOES NOT PREVENT, stated plainly so nobody reads more into it:
        - Twins arriving OUT OF BAND. Anything writing into `WIKI_ROOT`
          directly still creates them freely, and `docs/SPEC.md` §4.9 treats
          syncing a macOS-written Korean vault onto Linux as normal. What is
          closed is this app as a SOURCE of twins. `ambiguous_targets()`
          remains the detection surface and must stay.
        - Twins in the `.srcs` HISTORY tree. Creating NFC over a SOFT-DELETED
          NFD page still leaves two visually identical history files. Guarding
          that would contradict itself: the legitimate self-rename below
          MANUFACTURES one, since `move_page()` leaves a `[moved to ...]`
          tombstone at the departed spelling. Histories are not link targets
          and the leftover reads as an ordinary deleted page.
        - Twin DIRECTORY names (`노트(NFD)/a.md` beside `노트(NFC)/b.md`). Only
          the leaf's parent is scanned HERE. This bullet used to end "that
          question needs answering first", listing the state as tolerated;
          it was answered immediately afterwards, still in round 47, and the
          state is now refused too -- by
          `_check_no_directory_composition_twin()` below, which is a separate
          method precisely because it fires on a different event (a new
          DIRECTORY being created, not a new page). Measured before that:
          `write_page("노트(NFD)/a.md")` then `write_page("노트(NFC)/b.md")`
          left `list_page_paths()` reporting `['노트/a.md', '노트/b.md']`.
        - Case-insensitive aliasing (GPC-191), which is a deliberately-deferred
          decision this must not quietly absorb: the fold here is composition
          only and never casefolds.
        """
        name = page_path.name
        names = self._sibling_names_for_composition_check(name, page_path.parent, rel_path=rel_path, caller=caller)
        key = unicodedata.normalize("NFC", name)
        parent_rel = posixpath.dirname(rel_path)
        for other in names:
            # A byte-identical entry is never its own twin. Reachable on a
            # FOLDING filesystem, where the listing hands back the folded
            # spelling of the very file being created -- though in practice
            # such a file makes `page_exists_live` True and this method is
            # never called at all.
            if other == name:
                continue
            if unicodedata.normalize("NFC", other) != key:
                continue
            other_rel = posixpath.join(parent_rel, other)
            # `allow` is a full rel path, never a bare basename, and that
            # matters: `move_page("A/회의(NFD).md", "B/회의(NFC).md")` where B
            # ALREADY holds a twin is a real twin creation, which a
            # basename-only exclusion would wave through.
            if allow is not None and other_rel == allow:
                continue
            logger.warning(
                "%s: refusing %r -- %r in the same directory is the same name in a different Unicode composition",
                caller,
                rel_path,
                other_rel.encode("unicode_escape").decode("ascii"),
            )
            raise CompositionTwinError(rel_path, other_rel, operation=operation)

    def _sibling_names_for_composition_check(
        self,
        name: str,
        directory: Path,
        *,
        rel_path: str,
        caller: str,
    ) -> list[str]:
        """The entries `name` has to be compared against, or `[]` when there
        is provably nothing to compare it with. Shared by both composition
        gates so the fast path and the not-listable policy are stated ONCE --
        found auditing this in round 47, when the directory gate was added and
        would otherwise have carried a second, drift-prone copy of both.

        THE FAST PATH IS NOT `name.isascii()`, and the difference is not
        pedantry -- see `_ASCII_WITH_A_NON_ASCII_TWIN`'s own comment for the
        enumeration.

        AN UNLISTABLE DIRECTORY FAILS CLOSED (`StorageAccessError`, a mapped
        500), deliberately, and it is worth writing down why since the other
        choice is defensible on its face: before this gate existed, creating
        a page inside a mode-0o333 directory (writable and executable but not
        READABLE) succeeded, and now it 500s -- asymmetrically, since an
        ASCII-named page in the same directory still succeeds, because for an
        ASCII name there is provably nothing a listing could have told us.
        Treating "cannot list" as "nothing to collide with" would keep that
        create working. It was rejected on a measurement, not a preference:
        a vault containing a directory this process cannot list ALREADY
        answers `GET /pages`, `/graph`, `/ambiguous-targets` and every other
        wiki-wide sweep with exactly this same `StorageAccessError` (see
        `_list_vault_paths()`, and `tests/test_errors.py`'s
        `test_a_storage_access_failure_does_not_put_the_servers_path_in_the_response`).
        So the "prior behaviour" being preserved would be a successful write
        into a vault that cannot be listed at all, and the page it creates is
        one nothing in this app can enumerate. Failing closed reports the
        misconfiguration at the write too, instead of silently creating the
        one state -- an unaddressable twin -- this gate exists to prevent,
        blind. This is data hygiene, not a security boundary: nothing is
        destroyed either way, and an out-of-band writer can still make the
        pair (see `_check_no_composition_twin()`'s WHAT IT DOES NOT PREVENT).

        `rel_path`/`caller` are for the log line only: the client-facing
        `StorageAccessError` withholds `str(exc)` because it carries an
        absolute server path, which makes that log the only diagnostic.
        """
        if name.isascii() and not _ASCII_WITH_A_NON_ASCII_TWIN.intersection(name):
            return []
        try:
            return _directory_entry_names(directory)
        except (FileNotFoundError, NotADirectoryError):
            # A directory that does not exist yet holds nothing to collide
            # with. One that is a plain file was already rejected, earlier at
            # every call site, by `_check_no_directory_collision()`.
            return []
        except OSError as exc:
            logger.error(
                "%s: permission/OS error listing the directory of %r while checking for a composition twin: %s",
                caller,
                rel_path,
                exc,
            )
            raise StorageAccessError(rel_path) from exc

    def _check_no_directory_composition_twin(self, rel_path: str, *, caller: str, operation: str = "create") -> None:
        """The other half of `_check_no_composition_twin()` above, at the
        other event -- found auditing this in round 47. That one fires when a
        PAGE is created; this one fires when a DIRECTORY would be, and refuses
        to create one whose NFC fold equals a directory entry already sitting
        beside it.

        WHAT IT CLOSES, measured in this project's own container before the
        fix: `write_page("노트(NFD)/a.md")` followed by
        `write_page("노트(NFC)/b.md")` -- two ordinary PUTs on the public API,
        neither of which the leaf gate can see, since each leaf is alone in
        its own parent -- left `list_page_paths()` reporting
        `['노트/a.md', '노트/b.md']`. That is the reported bug itself: two
        paths that render pixel-identically, one `[[노트/a]]` key between the
        pair's directories, and no spelling that addresses either folder.

        SCOPE IS THE FIRST ANCESTOR THAT DOES NOT EXIST YET, and only that
        one. Not "every ancestor of every write", which is a different and
        WRONG check: it would refuse writes into a twinned folder that
        ALREADY exists, and an already-twinned vault staying writable is a
        hard constraint here (twins arrive out of band -- Obsidian on a Mac,
        Dropbox/JuiceFS, `git checkout` -- and this module treats that as
        first class). Hanging the check on creation instead gives the same
        `else:`-branch safety argument the leaf gate has: an existing
        directory is skipped outright, so nothing that is already there is
        ever re-litigated. Once the first missing ancestor is found the walk
        STOPS: everything below it has a parent that does not exist either,
        so there is nothing there for it to collide with, and at most one
        `scandir` is ever paid.

        THE TRADE THIS TAKES, stated plainly because it is a real loss.
        Canonicalizing a FOLDER by moving its pages out one at a time --
        `move_page("노트(NFD)/a.md", "노트(NFC)/a.md")`, repeated -- is now
        refused: the first move creates the second folder while the first
        still holds the remaining pages, which is precisely the state this
        gate exists to prevent, and no gate can distinguish "step 1 of a
        careful migration" from "the bug". Refusing it is the trade taken,
        because the alternative this app explicitly supports is strictly
        better anyway: rename the directory OUT OF BAND on disk -- both
        `<root>/<dir>/` and `<root>/<history_dirname>/<dir>/`, the two halves
        of this module's own layout convention -- which moves every page and
        every page's history in one atomic step, with no window in which the
        twin pair exists at all. Out-of-band mutation of the vault is
        first-class here (see this module's docstring); a half-migrated twin
        pair is not.

        NOT APPLIED TO THE `.srcs` TREE, for the same reason the leaf gate
        isn't: the history tree mirrors the live tree, so a live-tree refusal
        that lands before any `mkdir`/`SimpleRCS(...)` means the mirrored
        directory is never created either. Verified by
        `test_a_refused_directory_composition_twin_leaves_nothing_behind`.
        """
        parts = Path(rel_path).parts
        for i in range(1, len(parts)):
            segment = parts[i - 1]
            ancestor = self.root.joinpath(*parts[:i])
            try:
                if _mode(ancestor):
                    continue
            except OSError as exc:
                logger.error(
                    "%s: permission/OS error checking ancestor %r of %r for a composition twin: %s",
                    caller,
                    "/".join(parts[:i]),
                    rel_path,
                    exc,
                )
                raise StorageAccessError(rel_path) from exc
            parent_rel = "/".join(parts[: i - 1])
            names = self._sibling_names_for_composition_check(
                segment, ancestor.parent, rel_path=rel_path, caller=caller
            )
            key = unicodedata.normalize("NFC", segment)
            for other in names:
                # Byte-identical is never a twin -- and on a FOLDING
                # filesystem it is also unreachable, since `ancestor.exists()`
                # above already returned True for the folded spelling.
                if other == segment or unicodedata.normalize("NFC", other) != key:
                    continue
                # No `is_dir()` filter, same as `_directory_entry_names()`'s
                # own docstring argues for the leaf gate: a twin-named FILE
                # standing where this directory would go is just as
                # indistinguishable on screen, and filtering would cost a
                # `stat` per entry to permit it.
                other_rel = posixpath.join(parent_rel, other)
                logger.warning(
                    "%s: refusing %r -- its %r segment would be a second folder beside %r, "
                    "the same name in a different Unicode composition",
                    caller,
                    rel_path,
                    segment.encode("unicode_escape").decode("ascii"),
                    other_rel.encode("unicode_escape").decode("ascii"),
                )
                raise CompositionTwinError(rel_path, other_rel, operation=operation, segment=segment)
            # The first missing ancestor is the last one worth looking at:
            # every deeper one has a parent that does not exist, so its own
            # listing is empty by construction.
            return

    def _check_no_history_directory_collision(self, rel_path: str) -> None:
        """The `.srcs`-history-tree counterpart to
        `_check_no_directory_collision()` above -- closes a DISTINCT
        collision that method's own docstring explicitly (and, per round
        40's audit, WRONGLY) claimed could never happen for history
        paths.

        `_check_no_directory_collision()`'s docstring reasons that
        `foo.md` and `foo.md/bar.md` -- the one pair it actually analyzes
        -- never collide in the `.srcs` tree, since `foo.md`'s history is
        the flat file `.srcs/foo.md.srcs`, a different name from the
        DIRECTORY `.srcs/foo.md/` that `foo.md/bar.md`'s own history
        would need. True for that one pair -- but `_history_fs_path()`
        doesn't map `rel_path -> rel_path`, it maps `rel_path ->
        f"{rel_path}.srcs"` (a flat SUFFIX appended to the whole path,
        not a parallel subtree) -- so an entirely DIFFERENT pair collides
        instead: an ordinary, non-colliding-in-the-LIVE-tree page
        literally named `X.md.srcs/anything.md` needs
        `.srcs/X.md.srcs/anything.md.srcs` to exist, which means
        `.srcs/X.md.srcs/` itself must be a DIRECTORY -- but that's the
        EXACT flat file `X.md`'s own history already occupies (or would
        occupy). Found auditing this in round 40: with no auth in this
        POC (`dependencies.get_author`'s own docstring), any client could
        PUT `X.md.srcs/anything.md` first, then PUT (or already have)
        `X.md` fail with a generic 400 `InvalidPagePathError` -- clean,
        not a crash, but with no indication what happened, and no
        recovery: `delete_page()` deliberately never removes `.srcs`
        history (soft-delete/tombstone is a documented, intentional
        design goal), so deleting the squatting page does NOT free the
        directory it created -- `X.md` became PERMANENTLY unwritable
        through the API, a real, trivially-triggerable, unauthenticated
        denial-of-service against any page name, including ones that
        don't exist yet.

        Mirrors `_check_no_directory_collision()`'s own two-direction
        shape, just walking `f"{rel_path}.srcs"`'s own path segments
        (its TRUE location in the history tree) instead of `rel_path`'s
        live-tree segments, rooted at `root / history_dirname` instead of
        `root`:
        - Forward (some earlier page's history already occupies an
          ancestor segment of MY OWN history path as a plain file): an
          ancestor of `f"{rel_path}.srcs"`, under the history tree,
          already exists and isn't a directory.
        - Reverse (some earlier page already created a nested history
          directory at the EXACT location my own history file needs):
          `_history_fs_path(rel_path)` itself already exists as a
          directory.

        Called from FOUR places, at the same "before SimpleRCS is ever
        opened, before anything commits" point `_check_no_directory_collision()`
        is -- this list said "both `write_page()` and `delete_page()`"
        until round 47, which is the scope a future change would have been
        checked against and is not what the code does:

        - `write_page()`, the original caller.
        - `delete_page()`, which can hit this exact collision too, the
          first time it ever seeds real history for a page placed directly
          on disk (this module's own documented Dropbox/JuiceFS-sync
          scenario) whose would-be history location was, in the meantime,
          squatted by an unrelated write.
        - `move_page()`, on the DESTINATION only -- the source's history
          already exists where it is, and this check is about where one is
          about to be created.
        - `_reconcile_one()`, unattended, on EVERY page in the vault on
          every sweep. That is the one worth knowing about before widening
          anything here: an already-existing page placed directly on disk
          with a `.srcs` path segment -- exactly the reads the "deliberately
          checked only here" paragraph below goes out of its way to keep
          working -- is reported in `ReconcileReport.failed` on every sweep
          and can never be captured. That is the intended reading of the
          structural rule (nothing legitimate should create such a page, and
          reconcile's job is to seed history for one, i.e. to WRITE), not an
          accident, but it is a write-shaped consequence of a rule whose
          rationale is written entirely in terms of client-initiated writes.

        Two checks, not one -- an EXISTENCE-based pair (mirroring
        `_check_no_directory_collision()`'s own forward/reverse shape)
        PLUS a STRUCTURAL, existence-independent one:

        The existence-based pair alone is NOT enough to prevent the
        actual attack this finding describes, only to give it a cleaner
        error message: in the finding's own repro, the squatting write
        (`X.md.srcs/anything.md`) happens BEFORE `X.md` ever exists --
        there is nothing on disk yet for an existence check to detect a
        collision against, so the squat still succeeds, still creates
        `.srcs/X.md.srcs/` as a real directory, and `X.md` is still
        permanently blocked afterward, just with a clearer 400 instead of
        a confusing one. Closing the actual vulnerability requires
        refusing the SQUATTING write itself, unconditionally, regardless
        of whether the colliding sibling currently exists: `_history_fs_path()`
        ALWAYS appends the literal suffix `".srcs"` (hardcoded, not
        `self.history_dirname` -- verified directly against that
        method), so ANY live-tree path segment that is EXACTLY
        `"{name}.srcs"` is unconditionally hazardous -- it's the flat
        history-file name every possible page named `"{name}"` would
        ever need, whether or not that page has been created yet. This
        can only ever be an ANCESTOR segment, never the leaf: page paths
        always have `require_md_suffix=True`, which forces the leaf
        segment to end in `.md`, never bare `.srcs` -- exactly the shape
        the attack needs (a live-tree DIRECTORY prefix, not a filename).

        Deliberately checked only here (on the four write-shaped paths
        listed above), NOT inside `_normalize_rel_path()` itself (used
        by every READ operation too): rejecting this segment SHAPE
        unconditionally is correct for NEW writes (nothing legitimate
        should ever create it), but retroactively 400ing every READ of an
        already-existing page that happens to have this segment shape
        (e.g. one placed directly on disk before this fix existed) would
        be a real regression for content this module's own docstring
        already treats as a first-class, supported scenario -- reads stay
        governed by the existence-based checks above instead.

        Accepted, narrower residual gap, not closed by this fix: unlike
        `_check_no_directory_collision()` (whose mutual exclusion against
        a CONCURRENT colliding write comes from `_locked_for_write()`
        also holding every LIVE-tree ancestor's lock, closed in round 34),
        this check's own history-tree ancestors aren't covered by that
        same lock set -- `rel_path="foo.md"` and
        `rel_path="foo.md.srcs/bar.md"` share no LIVE-tree ancestor
        prefix at all, so two genuinely concurrent writes to this exact
        colliding pair could both pass the EXISTENCE-based half of this
        check before either commits (the new STRUCTURAL half above isn't
        subject to this race at all -- it never depends on what currently
        exists on disk, so it closes the primary, deterministic,
        single-actor vulnerability regardless of timing). The residual
        concurrent race for the existence-based half is a narrower,
        separate hardening step, in the same spirit as how round 33 first
        added `_check_no_directory_collision()`'s sequential check and
        round 34 closed ITS OWN concurrent race as a distinct, later
        step.
        """
        if any(part.endswith(".srcs") for part in rel_path.split("/")):
            raise InvalidPagePathError(
                rel_path,
                "path must not contain a segment ending in '.srcs' -- reserved, since it would "
                "collide with the flat history-file name every page named that way (minus the "
                "'.srcs' suffix) needs",
            )
        history_rel_parts = Path(f"{rel_path}.srcs").parts
        history_root = self.root / self.history_dirname
        try:
            for i in range(1, len(history_rel_parts)):
                ancestor = history_root.joinpath(*history_rel_parts[:i])
                if (mode := _mode(ancestor)) and not stat.S_ISDIR(mode):
                    raise InvalidPagePathError(
                        rel_path,
                        "path's history location collides with an existing page's history "
                        f"file at {'/'.join(history_rel_parts[:i])!r} (under the history tree, "
                        "used here as a directory prefix)",
                    )
            if stat.S_ISDIR(_mode(self._history_fs_path(rel_path))):
                raise InvalidPagePathError(
                    rel_path,
                    "path's history location collides with another page's history nested underneath it",
                )
        except OSError as exc:
            logger.error("permission/OS error checking for a history-tree directory collision on %r: %s", rel_path, exc)
            raise StorageAccessError(rel_path) from exc

    def resolve_readable_path(self, path: str) -> Path:
        """Resolves any path under `root` (not just `.md` pages) to a real
        filesystem path — used for serving static assets (images, etc.)
        referenced by `![[embeds]]`. Deliberately `LocalFileStorage`-specific
        rather than part of `WikiStorage`: "serve this as a raw file" isn't a
        coherent operation for every possible storage backend (e.g. an
        S3-backed implementation would want to redirect to a signed URL, not
        stream bytes through this process) — see moziwiki/routers/assets.py.
        """
        rel_path = self._normalize_rel_path(path, require_md_suffix=False)
        return self._page_fs_path(rel_path)

    #: Where an uploaded attachment lands. One directory, at the vault root,
    #: because docs/SPEC.md §4.10 D7 says attachments are not split per
    #: corpus -- and because the caller does NOT get to choose: a filename
    #: that could name a directory is a filename that could name someone
    #: else's directory, and this method owns the destination so that
    #: question never has to be answered per request.
    ASSET_DIRNAME = "attachments"

    def store_asset(self, filename: str, data: bytes, *, author: str = "anonymous") -> str:  # noqa: ARG002 -- used by GitFileStorage
        """Writes an uploaded attachment into the vault and returns its path.

        **It never overwrites.** That is the one property this method exists
        to guarantee, and it is not politeness: attachments have no version
        history at all (docs/SPEC.md §4.10 D10 -- SimpleRCS stores text
        deltas and the history path calculation only looks at `.md`), so
        writing over `report.xlsx` destroys the previous one outright. The
        only trace left would be the §9.5 git snapshot, at 15-minute
        granularity. A page write can afford last-write-wins because a page
        can be recovered; this cannot, so a colliding upload becomes
        `report-1.xlsx` instead -- the same numeric de-duplication Obsidian
        itself performs, which D4 notes is what keeps basename collisions
        rare in practice.

        Path safety is `_normalize_rel_path`'s, not a second implementation
        of it: the name is joined to `ASSET_DIRNAME` and run through the same
        validation every page path gets (control characters, `.`/`..`
        segments, dot-prefixed segments, byte lengths) with the `.md`
        requirement lifted, exactly as `resolve_readable_path()` does. What
        is checked HERE is only what is specific to a name arriving from a
        browser rather than from a route parameter: that it names a file and
        not a path. A separator in an upload's filename is not a directory
        the uploader may pick -- it is the uploader picking a directory.

        NFC on the way in, matching every other free text this app durably
        stores. Two uploads whose names differ only by Unicode composition
        would otherwise become two files that D4 then has to refuse as an
        ambiguous embed -- a collision this app created for itself, on a
        normalization-preserving filesystem, out of two names a person would
        call identical.

        Raises `InvalidPagePathError` for a name that cannot be stored and
        `StorageAccessError` if the write fails. The extension allowlist is
        deliberately NOT here: `routers/assets.py` holds the single
        definition this app checks against (`EMBEDDABLE_EXTENSIONS`, D5), and
        a second copy in the storage layer is the way those two silently
        diverge.
        """
        if not filename or filename in (".", ".."):
            raise InvalidPagePathError(filename, "an upload needs a filename")
        # Both separators, not just the platform's: this name came off a
        # multipart part, so it is whatever the client chose to send.
        if "/" in filename or "\\" in filename:
            raise InvalidPagePathError(filename, "an upload filename must not contain a path separator")

        stem, dot, suffix = unicodedata.normalize("NFC", filename).rpartition(".")
        if not dot:
            stem, suffix = filename, ""
        base = self._page_fs_path(self._normalize_rel_path(self.ASSET_DIRNAME, require_md_suffix=False))

        # Bounded, and the bound is the point rather than the number: an
        # unbounded search is one an uploader can make expensive by uploading
        # the same name over and over. 1,000 is far past any real collision
        # (Obsidian's own de-duplication rarely passes single digits) and
        # refusing beyond it is honest -- a directory with a thousand
        # `report-N.xlsx` in it is a problem to be told about, not to grow.
        for n in range(0, 1000):
            candidate = f"{stem}{dot}{suffix}" if n == 0 else f"{stem}-{n}{dot}{suffix}"
            rel_path = self._normalize_rel_path(f"{self.ASSET_DIRNAME}/{candidate}", require_md_suffix=False)
            fs_path = self._page_fs_path(rel_path)
            # `_page_fs_path` resolves symlinks and refuses to leave the
            # root, so reaching here means `fs_path` is inside it. Asserted
            # against `base` as well, because that guarantee is about the
            # ROOT and this method also promises the attachments directory
            # specifically -- a symlinked `attachments` pointing elsewhere
            # inside the vault would satisfy the first and not the second.
            if fs_path.parent != base:
                raise InvalidPagePathError(filename, "an upload must land directly in the attachments directory")
            try:
                base.mkdir(parents=True, exist_ok=True)
                # "x" -- create-or-fail, in one syscall. The loop's whole
                # correctness rests on this rather than on an `exists()`
                # check above it: two uploads of the same name racing each
                # other both see "no such file", and only an exclusive
                # create makes one of them lose and try `-1`.
                #
                # Written under a temporary name and renamed, so a reader
                # (or Obsidian, or the orphan sweep) never sees a partial
                # file under the real one. The exclusive create is what
                # RESERVES the name; the rename is what fills it.
                tmp_path = fs_path.with_name(f"{fs_path.name}.tmp-{uuid.uuid4().hex}")
                with fs_path.open("xb"):
                    pass
                try:
                    tmp_path.write_bytes(data)
                    os.replace(tmp_path, fs_path)
                except BaseException:
                    tmp_path.unlink(missing_ok=True)
                    fs_path.unlink(missing_ok=True)
                    raise
            except FileExistsError:
                continue
            except OSError as exc:
                raise StorageAccessError(f"could not store the attachment: {exc}") from exc
            return rel_path

        raise InvalidPagePathError(filename, "too many attachments already share this name")

    # -- SimpleRCS helpers ------------------------------------------------

    @staticmethod
    def _close(rcs: SimpleRCS, rel_path: str) -> None:
        """Explicitly closes the handle SimpleRCS opened for us.

        SimpleRCS only closes it in `__del__`; relying on GC timing for file
        handles is asking for FD exhaustion under load, so we close eagerly.

        `rel_path` (required, not optional) is used only for the
        StorageAccessError this raises on a close failure -- found
        auditing this in round 24: `rcs.stream.close()` calls `flush()`
        internally on a buffered file object, and `flush()` re-raises any
        OSError encountered writing out buffered data (disk-full/ENOSPC, a
        transient I/O error on a synced/network-mounted directory, EIO --
        the exact class of failure this module's own docstrings repeatedly
        treat as real, e.g. write_page's own `except OSError` on
        `rcs.commit()`). Every caller of this method USED TO invoke it from
        an unguarded `finally:` -- an exception raised THERE propagates past
        every sibling `except` clause of that same try/except/finally
        statement (finally runs after exception handling has already been
        decided), bypassing this class's entire StorageAccessError-mapping
        discipline even though the try body itself completed successfully.
        Catching it here and re-raising as the properly-typed
        StorageAccessError (instead of letting a bare OSError escape)
        means callers' EXISTING `except StorageAccessError` handlers --
        including the ones several layers up in routers/*.py -- correctly
        catch it. That is still why this raises rather than swallowing, but
        the unguarded call sites themselves are gone: round 25 converted
        them, and all three callers today (`_close_in_finally()`,
        `_remove_stray_zero_commit_history_file()`, `_head_meta()`) wrap
        this in their own `except StorageAccessError` (found auditing this
        in round 47 -- the sentence still claimed the old shape in the
        present tense). New callers should go through `_close_in_finally()`
        below rather than writing a fresh unguarded `finally:` -- see that
        function's own docstring for why (round 25).
        """
        if rcs.owns_handle and not rcs.stream.closed:
            try:
                rcs.stream.close()
            except OSError as exc:
                logger.error(
                    "_close: failed to close history file handle for %r -- data written this "
                    "request may not be safely flushed to disk: %s",
                    rel_path,
                    exc,
                )
                raise StorageAccessError(rel_path) from exc

    @staticmethod
    def _close_in_finally(rcs: SimpleRCS, rel_path: str) -> None:
        """Calls `_close()` from an unguarded `finally:` block without
        letting a close-time failure MASK a different exception already
        propagating out of that same try/except/finally statement.

        Found auditing this in round 25: round 24 taught `_close()` to
        raise `StorageAccessError` on a close-time flush failure
        specifically so it wouldn't go unmapped -- but every call site
        except `_head_meta()`'s own (which wraps its call in a further
        try/except for a DIFFERENT reason -- to degrade to `{}` instead
        of raising at all, matching its own established philosophy) still
        called `_close()` directly from an unguarded `finally:`. By
        ordinary Python `finally` semantics, an exception raised INSIDE a
        `finally` block REPLACES whatever exception was already
        propagating from the `try` body -- the original survives only as
        `__context__`, invisible to both this class's own typed-exception
        callers and, several layers up, `moziwiki/errors.py`'s handlers.
        Concretely: a client requesting a version that genuinely doesn't
        exist could get a raw 500 instead of the correct 404
        (`VersionNotFoundError` masked by a close-time `StorageAccessError`
        in `get_version()`/`diff_versions()`), or a client whose
        optimistic-concurrency PUT/DELETE correctly failed a precondition
        could get a bare 500 instead of the 412 `ConflictErrorDetail` body
        (`PageConflictError` masked the same way in `write_page()`/
        `delete_page()`) -- exactly the kind of masked-error scenario this
        codebase has repeatedly hardened against elsewhere, reintroduced
        by round 24's own fix at the five sibling call sites that never
        got `_head_meta()`'s guard.

        `sys.exc_info()[0] is not None` inside a `finally:` block reliably
        tells us whether an exception is currently propagating THROUGH it
        (standard, correct Python idiom) -- if one is, the close failure
        is logged (not silently dropped -- an admin should still be able
        to see it happened) but NOT raised, so the original, more
        specific exception keeps propagating unchanged. If nothing was
        already propagating (the try body completed normally), the close
        failure IS the only problem to report, so it's raised exactly as
        `_close()` on its own already would.
        """
        # Captured BEFORE the try/except below, not inside its own
        # `except` handler -- by the time that handler runs, `_close()`'s
        # OWN `StorageAccessError` is itself "the currently handled
        # exception" from `sys.exc_info()`'s point of view, which would
        # make this always look non-None regardless of whether the
        # CALLER's frame had anything propagating beforehand. Checking it
        # here, before anything in this method has raised or caught
        # anything of its own, correctly reflects the caller's state.
        was_already_propagating = sys.exc_info()[0] is not None
        try:
            LocalFileStorage._close(rcs, rel_path)
        except StorageAccessError as close_exc:
            if was_already_propagating:
                logger.error(
                    "_close_in_finally: close() failed for %r while a different exception was "
                    "already propagating -- logging this close failure, not raising it, so it "
                    "doesn't mask the real error the caller is about to see: %s",
                    rel_path,
                    close_exc,
                )
            else:
                raise

    @staticmethod
    def _refuse_unstorable_text(rel_path: str, fields: Iterable[tuple[str, str]]) -> None:
        """Refuses a caller's operation BEFORE SimpleRCS is opened, naming
        the field whose text this history format cannot store.

        Round 56. Every defense this module had against the marker bug ran
        AFTER `commit()`, and a commit is not undoable -- SimpleRCS offers
        no rollback, the limitation docs/SPEC.md §4.7 records and this
        class documents at each of its post-commit checks. Those checks
        therefore convert a silent corruption into a loud one WITHOUT
        saving the page. Measured on an ordinary two-write page whose
        second write carried `message="whoever @admin"`: the `.srcs` grows
        224 -> 493 bytes, the call raises, and from then on `get_history`,
        `get_version`, `write_page` AND `delete_page` all raise for that
        page forever. The page cannot even be deleted through the API --
        there is no recovery inside the app at all, which is what makes
        pre-commit the only useful place to decide this.

        Deciding from the INPUT is also the only way to see the
        delta-line shape at all (see `_cannot_be_stored_in_srcs()`): that
        one commits clean, so there is no post-commit moment at which any
        check could fire.

        Takes `(name, value)` pairs in the CALLER's vocabulary, not this
        module's -- the name is quoted straight back to whoever is typing,
        so it has to be the thing they can find and edit ("content",
        "author", "message", "destination path"), not the parameter this
        layer happens to call it.
        """
        for name, value in fields:
            if _cannot_be_stored_in_srcs(value):
                logger.warning(
                    "refusing to commit %r: its %s carries a SimpleRCS block-header marker that "
                    "would corrupt the history file -- nothing was written",
                    rel_path,
                    name,
                )
                raise UnstorableTextError(rel_path, name)

    @staticmethod
    def _refuse_an_unstorable_capture(rel_path: str, caller: str, live_content: str, detail: str) -> None:
        """The capture's own half of `_refuse_unstorable_text()` above,
        deliberately NOT sharing it: the text here is not the caller's.

        `_capture_out_of_band_content()` commits what it found on disk --
        somebody else's Obsidian save, an importer's output, a `cat >`.
        The caller who is about to be refused did not write that text and
        very often cannot reach it, so this raises the plain
        `StorageCorruptionError` with the caller's own pre-existing-content
        wording (a 500) rather than `UnstorableTextError`'s 422 "rephrase
        that spot and save again", which would be a straightforward lie to
        someone with nothing to rephrase. `reconcile()` puts that same
        `reason` string into `ReconcileFailure.reason`, where the lie would
        be recorded rather than merely displayed.

        Placed before the capture's `commit()` for the same reason as the
        sibling check that already follows it: refusing here leaves the
        live file exactly as it was found, and leaves the caller's own
        change unapplied, which is the outcome the whole capture mechanism
        exists to protect. The difference is that this one also leaves the
        HISTORY untouched, where the post-commit check can only report
        damage it has already done.

        A separate method rather than an `if` inlined at the call site
        because that site is inside `_capture_out_of_band_content()`,
        already at mccabe 10; inlining it makes 11 and fails ruff's C901.
        """
        if _cannot_be_stored_in_srcs(_for_simple_rcs(live_content)):
            logger.error(
                "%s: the pre-existing content of %r carries a SimpleRCS block-header marker and "
                "cannot be captured as a version -- refusing before the caller's own change is "
                "applied, so the live file keeps those bytes",
                caller,
                rel_path,
            )
            raise StorageCorruptionError(rel_path, detail)

    def _remove_stray_zero_commit_history_file(self, rcs: SimpleRCS, history_path: Path, rel_path: str) -> None:
        """Cleans up after aborting write_page()/delete_page()'s seed-read
        OSError branch: SimpleRCS's own constructor physically creates
        `history_path` on disk (a real file, with a v2 header written to
        it -- verified directly against the installed simple_rcs package)
        the moment `SimpleRCS(str(history_path))` is constructed for a
        path that doesn't exist yet, *before* either function ever
        attempts the seed-read that can raise `OSError`. Aborting on that
        OSError (see the callers' own comments on why aborting, not
        silently proceeding without seeding, is required) stops the
        caller's edit/delete from completing -- but it does NOT undo
        SimpleRCS's own side effect: without this cleanup, the header-only
        `.srcs` file it already created is left behind on disk.

        That stray file isn't cosmetic debris -- it silently reintroduces
        the exact data-loss bug the abort itself was written to prevent,
        one call later: `_safe_exists(history_path, rel_path)` (this
        class's own `history_exists`/`history_existed` check) reports
        `True` for it (it IS a real file), so a client's natural retry
        after seeing the transient error (permissions flapping, a brief
        network/FUSE-mount hiccup -- the exact scenarios these seed-reads'
        own OSError branches already treat as real and expected) takes the
        "history already exists" branch instead of the seed-before-write/
        seed-before-tombstone branch -- silently skipping the seed
        entirely and permanently, with no trace of the original content
        anywhere once the retry succeeds (found auditing this in round 16:
        this is the SAME critical data-loss class round 15's OSError-abort
        fix set out to close, just moved one call later instead of
        eliminated).

        Best-effort: a second OSError removing the stray file (e.g. the
        SAME underlying permission problem that caused the original abort)
        is logged, not raised -- the original `StorageAccessError` the
        caller is about to raise already correctly reports the real
        failure; masking it behind a cleanup-step exception would only
        make the actual problem harder to diagnose. The now-still-stray
        file remains a known, narrow residual risk in that specific
        double-failure case, no worse than the pre-round-15 baseline.

        Same "best-effort, don't mask the real error" reasoning now also
        covers `_close()` itself (round 24: it can raise StorageAccessError
        on a close-time flush failure, see its own docstring) -- caught
        and logged here too, rather than letting it propagate and skip
        BOTH the unlink cleanup below AND the caller's own pending
        `raise StorageAccessError(...)` this whole cleanup exists to run
        ahead of.

        The now-empty DIRECTORY chain goes too, found auditing this in round
        50. Every caller reaches this method only just after
        `history_path.parent.mkdir(parents=True, exist_ok=True)`, and that
        one line creates a directory PER SEGMENT of a nested page path -- so
        unlinking the file alone undid half of its own statement. On
        `delete_page()`'s 404 and 412 branches that made a REJECTED request
        a permanent write: `DELETE /pages/never/existed/at/all.md` answered
        `404 Page not found` and left `.srcs/never/existed/at/` behind for
        good (measured; nothing in this class ever removed it -- not a later
        legitimate create-then-delete of the same page, not `reconcile()`).
        The segment names are entirely client-chosen and this POC has no
        auth (`dependencies.get_author`), so a loop of 404ing DELETEs was
        unauthenticated, unbounded directory and inode creation under
        `WIKI_ROOT`: measured at 5,564 directories from 500 requests in 6.1s
        on the dev box, all of them named by the caller.

        `rmdir()` per level, stopping at the first non-empty one, so a
        directory another page's history still needs is never touched -- and
        the floor is `<root>/<history_dirname>` itself, which is a fixture
        of the vault rather than debris.
        """
        try:
            LocalFileStorage._close(rcs, rel_path)
        except StorageAccessError as close_exc:
            logger.error(
                "Failed to close history file handle for %r while cleaning up a stray zero-commit file: %s",
                rel_path,
                close_exc,
            )
        try:
            history_path.unlink(missing_ok=True)
        except OSError as cleanup_exc:
            logger.error(
                "Failed to remove stray zero-commit history file for %r after aborting: %s",
                rel_path,
                cleanup_exc,
            )
            return
        self._remove_empty_ancestor_directories(history_path.parent, stop_at=self.root / self.history_dirname)

    def _refuse_if_the_bytes_read_are_not_this_page(
        self,
        page_path: Path,
        live_stat: os.stat_result,
        rel_path: str,
    ) -> None:
        """Do the bytes just read really belong to a file inside WIKI_ROOT, at
        this page's path? Round 52.

        `_normalize_rel_path()` answers "does this path escape the root" ONCE,
        at the top of an operation, and calls that answer "defense-in-depth
        against symlink escapes". It resolves symlinks, so `rel_path` -- and
        therefore `page_path` -- is already the canonical, resolved identity;
        an internal symlink alias has collapsed onto its target by the time
        anything here runs. But the capture OPENS that path much later, and
        `open()` follows whatever symlink is there by THEN. In a vault a
        second person can write to -- the Obsidian/Dropbox/JuiceFS shared
        directory this module's own docstring treats as the normal case -- a
        loop that swaps `page.md` between the real file and a link to
        `~/.ssh/id_rsa` gets the outside file's content committed as a version
        of that page, retrievable ever after through `GET /pages/{path}/
        versions/{v}`, because `.srcs` history is never deleted. No other
        user's traffic is needed to drive it: `POST /reconcile` sweeps every
        page on demand. Measured before this check, on APFS: 400
        `reconcile()` calls against a swapping attacker produced a version of
        the page holding the private key.

        Two conditions, and they answer two different questions:

        - the path's CURRENT real target has to be inside the root. This
          catches the swap that is still in place.
        - that target has to be the very file the descriptor read (`dev`,
          `ino`). This catches the swap that was reverted in the microseconds
          between the read and the check -- which is the shape that actually
          leaked, since the check above alone would see a perfectly ordinary
          in-root file.

        The second condition also fires for an ordinary external atomic save
        landing in that same window, which is why it does not borrow the
        first one's "escapes the wiki root" wording: nothing escaped, the file
        was replaced. Refusing is safe either way -- this runs before anything
        has been committed or overwritten -- and for `write_page()`/
        `delete_page()` it only moves a refusal those two would reach anyway
        at their pre-rename witness check.
        """
        root_resolved = self.root.resolve()
        try:
            real = Path(os.path.realpath(page_path))
            inside_root = real.is_relative_to(root_resolved)
            current = os.stat(page_path) if inside_root else None
        except OSError as exc:
            logger.error(
                "capture: could not confirm that the live file for %r is still inside the wiki root: %s",
                rel_path,
                exc,
            )
            raise InvalidPagePathError(rel_path, "path escapes the wiki root") from exc
        if not inside_root:
            logger.error(
                "capture: the live file for %r resolved OUTSIDE the wiki root while its content was "
                "being read -- refusing to commit a file from outside the vault as a version of this page",
                rel_path,
            )
            raise InvalidPagePathError(rel_path, "path escapes the wiki root")
        if current is None or (current.st_dev, current.st_ino) != (live_stat.st_dev, live_stat.st_ino):
            logger.error(
                "capture: the live file for %r was replaced by a different file while its content "
                "was being read -- refusing to commit those bytes as a version of this page",
                rel_path,
            )
            raise LiveFileChangedError(
                rel_path,
                "another program replaced this page's file while its current content was being "
                "read -- nothing was changed; re-read the page (read_page, or GET /pages/<path>) "
                "and retry",
            )

    def _refuse_if_the_file_moved_under_the_read(
        self,
        before: os.stat_result,
        after: os.stat_result,
        read_bytes: int,
        rel_path: str,
        caller: str,
    ) -> None:
        """Did the file hold still for the whole of the capture's read? Round 53.

        Its sibling above asks whether the bytes came from the right FILE.
        This asks whether they are a whole file at all -- a different
        question, and the one the TORN READ is about (see this module's
        docstring's residual list). An external writer that rewrites a page
        in place truncates first and writes after (`cmd > page.md`,
        `rsync --inplace`, an importer written in Python), so there is a
        window in which the path holds a PREFIX of what that program is
        producing -- 0 bytes of 1,377 at the extreme, but 500 of 1,377 is
        the same bug and is the shape a big producer spends most of its
        time in. Commit that prefix as an `(external edit)` version and the
        caller's rename then destroys the real bytes: history ends up
        asserting that somebody emptied -- or truncated -- a page nobody
        did.

        Two clauses, and each sees a case the other misses:

        - the two `fstat()`s disagree on `st_size` or `st_mtime_ns`. Another
          writer moved the file WHILE it was being read.
        - the bytes read are not the size the file claims. For a regular
          file, `read()` to EOF returns exactly `st_size` bytes; anything
          else means the file grew after the read hit EOF (the common shape
          -- a producer briefly behind our reader) or was truncated after
          it. This clause survives a coarse `st_mtime_ns`: on the ext4
          volume the Dockerfile ships, mtime moves in whole milliseconds,
          so a writer whose chunks land inside one tick is invisible to the
          first clause and not to this one. `S_ISREG` guards it because
          `st_size` means nothing for the other file types.

        This NARROWS the torn read; it does not close it, and round 54 had
        to make the boundary sharper than "narrows". What this sees is a
        writer whose write lands INSIDE the observation window above, which
        is one `open`, one `read` and two `fstat`s wide -- tens of
        microseconds. It does NOT see "a writer part-way through writing",
        which is what this docstring and the module's residual list both
        implied: a producer that writes in bursts and happens to be idle at
        that instant presents a file that is perfectly still, self-
        consistent, and a PREFIX of its output all at once. Measured with
        the same `/bin/sh` producer and only a `sleep` added to its loop,
        this check refuses 10/10 at a continuous cadence and **0/10** at
        4.8ms, 9.6ms and 31.6ms, while the half-written version is
        committed 10/10 in every one of those intermittent cells. The
        module docstring carries that table, the held-truncated residual,
        and the post-rename check that was measured and rejected.

        The false-positive rate is structurally zero rather than merely
        small, which is the bar this guard had to clear before it could
        ship: nothing this class does between the two observations touches
        the live file (the capture only appends to the separate `.srcs`, and
        new content is written to a temp file under another name), so a
        mismatch is always somebody else. Measured the way round 52 measured
        the witness's -- sustained ordinary traffic through the real uvicorn
        server, 8 concurrent clients, 3,296 requests in 23.0s (1,200
        updating writes, 96 deletes, 400 `reconcile()` sweeps, 128 creates),
        no external writer anywhere: this check RAN 13,573 times and refused
        **0**, with 0 of these log lines and 0 of
        `_warn_if_the_capture_looks_torn()`'s. Repeated on the shipped tree:
        13,575 executions, 0 refusals again.

        Cost is one `fstat()` on a descriptor that is already open: median
        0.62-1.25us across three runs, flat in page size as a `stat()` is,
        against a whole `write_page()` of 0.52ms (1 KB) to 1.87ms (92 KB).

        What it buys, measured against a real `cmd > page.md` through
        `/bin/sh`, 10 trials per cell, on APFS. `stream` is a producer
        writing 4 MB continuously -- the exact figure is stated once, in
        the module docstring's residual list, rather than restated here,
        because this file carried two different byte counts for the one
        producer until round 55 measured the output and found this copy
        wrong. It writes at the microsecond the capture reads, so the
        capture reads a PREFIX; `burst` is the same
        producer with a `sleep` in its loop, at a measured 31.6ms cadence
        -- the ordinary shell importer; `hold` is round 52's own shape, a
        producer that truncates and computes before writing a word:

            shape    op        round 52                 round 53/54
                               lost  half-written ver   lost  half-written ver
            stream   write     0/10      10/10          0/10      0/10
            stream   delete    0/10      10/10          0/10      0/10
            burst    write    10/10      10/10         10/10     10/10
            burst    delete   10/10      10/10         10/10     10/10
            hold     write    10/10      10/10         10/10     10/10
            hold     delete   10/10      10/10         10/10     10/10

        The `burst` rows are round 54's, and they are here because the
        `stream` rows on their own read as though this check had closed
        "the writer that is still writing" -- it closed the writer that is
        still writing DURING THE READ, which a saturating producer is and
        an intermittent one is not.

        The `stream` rows are what this check closes, and the column that
        moves is the SECOND one: round 52's content witness already stopped
        the producer's bytes being destroyed there (the pre-rename re-read
        no longer matches a file that has grown since), but it stops them
        AFTER the capture has already committed the prefix it read as an
        `(external edit)` version -- a version of a state that was never a
        whole file, left behind in the page's permanent history by a call
        that then failed. Refusing before the commit is what removes it.

        Refusing is the safe answer and costs the caller a retry: nothing
        has been committed and nothing overwritten at this point, so the
        external program's bytes stay on disk for the next
        `write_page()`/`reconcile()` to capture whole.
        """
        grew = stat.S_ISREG(after.st_mode) and read_bytes != after.st_size
        moved = (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
        if not (grew or moved):
            return
        logger.warning(
            "%s: the live file for %r changed while its current content was being read "
            "(%d bytes read; size %d -> %d, mtime_ns %d -> %d) -- another program is part-way "
            "through writing it, so those bytes are not a version and were not committed",
            caller,
            rel_path,
            read_bytes,
            before.st_size,
            after.st_size,
            before.st_mtime_ns,
            after.st_mtime_ns,
        )
        raise LiveFileChangedError(
            rel_path,
            "another program is part-way through writing this page's file -- nothing was "
            "changed; wait for it to finish, then re-read the page (read_page, or "
            "GET /pages/<path>) and retry",
        )

    def _warn_if_the_capture_looks_torn(self, rel_path: str, caller: str, head: str | None, live_content: str) -> None:
        """Announce a capture that may be recording a half-written file. Round 53.

        The torn read that `_refuse_if_the_file_moved_under_the_read()` above
        cannot see -- a writer holding the page truncated across the whole
        window -- was, until this round, COMPLETELY silent. Round 52 measured
        it at 4 out of 4 trials on `write_page()` and on `delete_page()` with
        zero log records at INFO or above anywhere in the call; re-measured
        here through a real `cmd > page.md`, 10 out of 10 and 10 out of 10,
        and announced 10 out of 10 and 10 out of 10. This does not prevent
        it. It ends the silence, which is the difference between a risk that
        is documented and one that is not.

        The signal is narrow on purpose: a capture that is about to commit an
        EMPTY page where history's HEAD had content. That is exactly the
        state a truncate-and-not-yet-written file presents, it is the state
        every one of those trials committed, and it is not a state ordinary
        traffic produces -- a page this API empties never reaches here (the
        capture compares against HEAD and finds no drift). Widening it to
        "much shorter than HEAD" would put a warning on every ordinary
        out-of-band deletion of a paragraph, which is the crying-wolf the
        refusal above is deliberately not doing either.

        That EMPTY predicate is also, exactly, what excludes the shape round
        54 measured: an importer writing in bursts
        (`for ...; do echo ...; sleep 0.02; done > p.md`) is captured
        mid-output, and mid-output is kilobytes, not zero. So this method
        returns on its first line for all 10/10 of those trials, which is
        why they emitted no record at any level at all. Nothing here can be
        widened to reach them without covering every honest out-of-band
        edit too -- a capture of 8 lines where HEAD had 1 is what a person
        adding 7 lines in Obsidian looks like, byte for byte. What round 54
        added instead is one level down and makes no claim: the capture's
        own INFO record at the end of `_capture_out_of_band_content()`,
        which states what was committed rather than that anything is wrong.

        It cannot be narrowed further than that, so the wording is a
        POSSIBILITY and not a finding: somebody really emptying a page in
        Obsidian produces the identical bytes, and this message has to be
        true for them too.

        Why here and not in `external_changes()` or `reconcile()`: both of
        those compare the LIVE file against HEAD, and by the time either
        runs the live file is the caller's new content and agrees with HEAD
        -- they correctly report the page in sync, because it is. The
        half-written state exists only in the instant this method is called
        in, and the only durable trace it leaves is the very commit about to
        be made. That instant is the only place the fact can be noticed at
        all.

        WARNING for the callers that go on to destroy those bytes, INFO for
        the ones that do not -- the same split, for the same reason, as the
        non-UTF-8 branch in `_capture_out_of_band_content()`.
        """
        if live_content.strip() or not (head or "").strip():
            return
        if caller in _CALLERS_THAT_DESTROY_THE_LIVE_FILE:
            logger.warning(
                "%s: the live file for %r is empty while this page's history has %d characters of "
                "content, so an empty version is being recorded as an external edit -- if another "
                "program had truncated this page and not yet written its output, that output is "
                "about to be overwritten or removed and will not be recoverable from this history",
                caller,
                rel_path,
                len(head or ""),
            )
        else:
            logger.info(
                "%s: the live file for %r is empty while this page's history has %d characters of "
                "content -- recording an empty version as an external edit; if another program had "
                "truncated this page and not yet written its output, this version is not that output",
                caller,
                rel_path,
                len(head or ""),
            )

    def _capture_out_of_band_content(
        self,
        rcs: SimpleRCS,
        *,
        rel_path: str,
        page_path: Path,
        history_path: Path,
        existing: list,
        history_exists: bool,
        page_exists_live: bool,
        caller: str,
        corruption_detail: str,
    ) -> _CaptureOutcome:
        """Commits the live `.md` file's content as a version of its own,
        if history doesn't already know about it.

        Returns a `_CaptureOutcome`. Its `status` is `"captured"` if it
        committed one, `"clean"` if history already had this exact content
        (or there is no live file, or the live file vanished before it could
        be read), and `"unreadable"` if the live file exists but isn't valid
        UTF-8, so there was nothing commitable to capture. Callers that only
        need "did anything get written" can test `.status == "captured"`;
        `reconcile()` needs the third case distinguished, because a page
        skipped for being unreadable is a page still carrying an uncaptured
        edit and has to be reported as such rather than counted as in-sync.

        Its `witness` records the exact bytes this method found at the live
        path -- or `_NO_LIVE_FILE` for a path that held nothing (see
        `_LiveFileWitness`) -- for the callers that go on to rename or unlink
        that file: it is what lets them tell, in the instant before they
        destroy it, that what is there is no longer what this method read.
        Round 51 -- see `_atomic_write()`'s and `delete_page()`'s own checks.

        It can also RAISE rather than return, which round 53 widened, so a
        caller must not assume a `_CaptureOutcome` is the only way out:
        `_refuse_if_the_bytes_read_are_not_this_page()` refuses bytes that
        came from a file other than this page's, and
        `_refuse_if_the_file_moved_under_the_read()` refuses bytes that are
        not a whole file -- a page another program is part-way through
        writing. Both raise `LiveFileChangedError` before anything has been
        committed or overwritten, which for `reconcile()` means one page
        filed as a per-page failure and the sweep carrying on. The third
        round-53 addition, `_warn_if_the_capture_looks_torn()`, does not
        refuse at all: it announces the half-written state that cannot be
        told apart from an honest one.

        This is the one implementation of the out-of-band-edit rule, and
        EVERY caller that is about to touch a page's live file goes through
        it -- `write_page()`, `delete_page()`, `move_page()` and
        `reconcile()`, each passing its own `caller` label. (That list used
        to omit `move_page()`, which is precisely the caller a reader
        auditing the round-51 witness most needs pointed at: it is the one
        whose own rename is guarded by its destination gates rather than by
        a witness.) The caller must already hold the page's write lock and
        own an open `rcs` for it; this method only ever appends a commit,
        and never touches the live file.

        The live copy of a page is a plain file in a directory anyone can
        open, so content routinely arrives without going through this class
        -- someone edits the page in Obsidian, Dropbox/JuiceFS syncs a copy
        in, an importer or `git checkout` rewrites it. `read_page()` serves
        that file (never `checkout()`), so the edit is immediately visible;
        what it is not, on its own, is a version. Committing it here, before
        the caller does whatever it came to do, is what keeps a page's
        history a description of what actually happened to it.

        Three distinct states reach this method, and all three are the same
        question -- "does history know this content?" -- which is why the
        decision below is made by COMPARING, not by inspecting
        `history_exists`:

        1. NO `.srcs` AT ALL. The original seed case: a page placed
           directly under WIKI_ROOT. Without a capture, the caller's own
           `commit()` would be SimpleRCS's "First Commit Case" -- seeding a
           brand-new history out of nothing but the caller's new content,
           destroying what was on disk with zero trace.

        2. `.srcs` EXISTS WITH ZERO COMMITS. A real file with a valid v2
           header and no commits -- what SimpleRCS's own constructor
           produces the moment it opens a not-yet-existing path, and a
           state this class documents surviving on disk (see
           `_remove_stray_zero_commit_history_file`). `history_exists` is
           True here, so the pre-widening `not history_exists` gate skipped
           the capture and case 1's data loss happened anyway.

        3. `.srcs` HAS A HEAD THE LIVE FILE HAS DRIFTED FROM. The ordinary
           Obsidian case. Before this, the caller committed straight on top
           of a HEAD that no longer matched disk, so the out-of-band edit
           was absorbed into their commit: one version, attributed to
           whoever hit Save, whose diff against its parent contained both
           edits mixed together, with the intermediate state recoverable
           from nowhere.

        `_CAPTURE_AUTHOR`/`_CAPTURE_LOG`, never the calling write's own
        `author` (which is what the pre-widening seed commit used): the
        caller did not make the edit being captured. See those constants.

        A live file this method cannot read splits three ways, and round 51
        corrected what the split is:

        - NON-UTF-8 content is SKIPPED, and now LOGGED (see that branch).
          There is no way to commit it as a text version, so there is
          nothing to capture. This paragraph used to justify skipping with
          "blocking the caller over an encoding issue in content they
          aren't touching helps nobody", which is not true of the callers
          that reach it: `write_page()` overwrites and `delete_page()`
          unlinks exactly that content, so they are touching precisely it.
          Skipping is still the decision (`reconcile()` needs the third
          status, and the pinned test in `tests/test_local_storage.py` says
          a DELETE of such a page still deletes) -- it just is not a
          decision that can be made quietly, hence the warning.

        - ENOENT does NOT abort: the file was removed by somebody else
          while this method was reading it, and a file that no longer
          exists has nothing to lose. Treated as `"clean"`, same as the
          `not page_exists_live` case above.

        - Any OTHER OSError ABORTS. EACCES is the shape this is written
          for: the content does exist and would be readable under normal
          conditions, so proceeding would overwrite or unlink genuinely
          recoverable content, which is the exact data loss this whole
          mechanism exists to prevent.
        """
        if not page_exists_live:
            return _CaptureOutcome("clean", _NO_LIVE_FILE)
        try:
            # `newline=""`, i.e. newline translation OFF -- found auditing
            # this in round 47. `read_text()`'s DEFAULT universal-newline
            # mode collapses every `\r\n` (and every bare `\r`) to `\n`,
            # while `rcs.checkout()` below returns HEAD's stored text
            # untranslated, so for any page whose live bytes contain `\r`
            # the two could never compare equal and the drift test said
            # "drifted" forever. CRLF is a first-class input here, not an
            # edge case: round 43 changed `schemas.
            # _has_dangerous_control_character` specifically to allow
            # `\r`, and this file's own round-43 comment calls CRLF "a
            # real, common shape". The result was that every `PUT` after
            # the first fabricated an `(external edit)` version describing
            # an out-of-band edit by a person who does not exist, into both
            # the page history and the wiki-wide recent-changes feed, and
            # it repeated on every save forever -- the exact phantom-
            # version pollution the `_with_simple_rcs_eol()` comment below
            # already guards the OTHER half of. It also broke this
            # mechanism's whole point: the fabricated commit's content had
            # the CRs stripped, so it was not "exactly what was there"
            # either. Reading the real bytes fixes both.
            #
            # Read as BYTES and decoded here rather than through
            # `read_text()`/text mode -- round 51 opened it explicitly for an
            # `os.fstat()`, round 52 dropped to bytes for two reasons. The
            # witness has to describe the bytes that were actually read (see
            # `_LiveFileWitness`), and taking it from `raw_live` is the only
            # form that also witnesses the non-UTF-8 file the decode below
            # rejects -- exactly the bytes `write_page()`/`delete_page()` go
            # on to destroy, and until this round the one live file they
            # destroyed with no check at all. `raw_live.decode("utf-8")` is
            # byte-for-byte what `open(..., encoding="utf-8", newline="")`
            # returned: `newline=""` is newline translation OFF, so the two
            # differ in nothing.
            #
            # TWO `fstat()`s, one either side of the read -- round 53, and
            # the pair is the point (see
            # `_refuse_if_the_file_moved_under_the_read()`). The one below
            # the read was already here for the symlink check; the one above
            # it is the new syscall, and it is what turns "these are the
            # bytes at the path" into "these are the bytes of a file that
            # held still while they were read".
            with page_path.open("rb") as live_file:
                before_stat = os.fstat(live_file.fileno())
                raw_live = live_file.read()
                live_stat = os.fstat(live_file.fileno())
            self._refuse_if_the_bytes_read_are_not_this_page(page_path, live_stat, rel_path)
            self._refuse_if_the_file_moved_under_the_read(before_stat, live_stat, len(raw_live), rel_path, caller)
            live_witness = _LiveFileWitness(exists=True, size=len(raw_live), digest=_bytes_digest(raw_live))
            live_content = raw_live.decode("utf-8")
        except UnicodeDecodeError:
            # Logged, not silent -- round 51. The bytes on disk are intact
            # and perfectly recoverable; what is missing is any way to
            # commit them as a TEXT version, which is why this returns
            # rather than aborting (see the docstring above). But both
            # destructive callers go on to overwrite (`write_page()`) or
            # unlink (`delete_page()`) exactly the file this branch just
            # declined to preserve, and until this round they did it with
            # no record anywhere at any level: no history entry, no error,
            # and not one log line. `reconcile()`, which destroys nothing,
            # reports the same page as `skipped` in its own report. A
            # deliberate non-capture that ends in the content being deleted
            # is still a deliberate decision (see
            # `tests/test_local_storage.py`'s
            # `test_delete_page_placed_directly_on_disk_with_non_utf8_content_still_deletes`),
            # but it has to be an ANNOUNCED one -- an administrator whose
            # Korean vault holds a CP949 note has exactly one chance to
            # learn the bytes are about to go, and this is it.
            #
            # The witness is still returned -- round 52. Nothing here can be
            # committed, but these bytes are still the ones the caller is
            # about to overwrite or unlink, so the pre-rename check has to
            # be able to tell that an external save replaced them in the
            # meantime (a CP949 note fixed up to UTF-8 by an importer
            # mid-delete used to be unlinked with the check switched off).
            if caller in _CALLERS_THAT_DESTROY_THE_LIVE_FILE:
                logger.warning(
                    "%s: the live file for %r is not valid UTF-8, so its current bytes cannot be "
                    "captured as a version -- they are about to be overwritten or removed and "
                    "will not be recoverable from this page's history",
                    caller,
                    rel_path,
                )
            else:
                # `reconcile()` reports the page as `skipped` in its own
                # report and `move_page()` carries the file to its new name
                # intact -- neither destroys anything, so neither gets the
                # warning above, whose whole content would be false for them.
                logger.info(
                    "%s: the live file for %r is not valid UTF-8, so its current bytes were not captured as a version",
                    caller,
                    rel_path,
                )
            return _CaptureOutcome("unreadable", live_witness)
        except FileNotFoundError:
            # BEFORE the `except OSError` below, which would otherwise
            # catch this -- round 51. That branch aborts the whole
            # operation on the argument (stated in the docstring above)
            # that "the content does exist and would be readable under
            # normal conditions -- proceeding would overwrite or unlink
            # genuinely recoverable content". True for EACCES; false for
            # ENOENT, which is the likeliest OSError on this exact path,
            # because this module's whole premise is a directory outside
            # tools write to and DELETE from: `rsync --delete`, a page
            # removed in Finder or Obsidian, a `git checkout` of a tree
            # without it. The `_safe_exists()` check that ran earlier
            # cannot cover it -- the file can go in between.
            #
            # There is nothing to capture, which is what `"clean"` already
            # means for the `not page_exists_live` case above, so each
            # caller gets its natural outcome instead of a 500 blaming a
            # permission problem that does not exist: `write_page()`
            # recreates the page, `delete_page()` finds the work already
            # done, and `reconcile()` files it the way its own guard's
            # comment already says it should ("an ordinary race for a
            # sweep over a directory people are editing, not an error") --
            # that guard checks `_safe_exists` and then handed the same
            # race to this read, which turned it into a `ReconcileFailure`.
            # A sweep run while anybody tidies the vault reported failures
            # for files that had merely been deleted.
            logger.info(
                "%s: the live file for %r was removed by something else while its pre-existing "
                "content was being read -- nothing to capture",
                caller,
                rel_path,
            )
            return _CaptureOutcome("clean", _NO_LIVE_FILE)
        except OSError as exc:
            logger.error("%s: permission/OS error reading pre-existing content for %r: %s", caller, rel_path, exc)
            # Gated on `not history_exists`, unlike the read above (which
            # runs for an existing-history page too, to detect drift).
            # This is NOT a symmetry oversight: despite its name,
            # `_remove_stray_zero_commit_history_file()` unlink()s
            # `history_path` UNCONDITIONALLY -- it never checks the commit
            # count itself, because its only caller could previously only
            # reach it on a path where SimpleRCS's constructor had just
            # created that file moments earlier. Calling it once real
            # history exists would delete the page's entire commit history
            # to clean up a file this method never created --
            # catastrophically worse than the stray header-only file it
            # exists to remove.
            #
            # When it does run, it also undoes SimpleRCS's own side effect
            # of physically creating `history_path` the moment it was
            # constructed. Without that, the stray header-only file makes
            # `history_exists` report True on this page's NEXT call (a
            # natural retry after a transient error), silently skipping
            # the capture on the retry and losing the original content
            # anyway -- the identical data-loss bug this abort exists to
            # prevent, just moved one call later (round 16).
            if not history_exists:
                self._remove_stray_zero_commit_history_file(rcs, history_path, rel_path)
            raise StorageAccessError(rel_path) from exc

        # `checkout()` only when `existing` is non-empty -- `rcs.log(limit=1)`
        # is the caller's already-validated answer to "does this history
        # have a HEAD at all". Calling `checkout()` on a zero-commit
        # `.srcs` is not a state SimpleRCS is documented to define a return
        # value for, and this must not depend on guessing one: `None` here
        # means "history knows nothing about this page's content", which is
        # precisely cases 1 and 2 above.
        head = rcs.checkout() if existing else None
        # `_with_simple_rcs_eol(live_content)`, not `live_content` --
        # SimpleRCS appends a trailing newline to any non-empty text it
        # commits (see that helper's own docstring), so HEAD as
        # `checkout()` returns it always carries one while a file written
        # by an outside tool may not. Comparing raw would report every such
        # page as drifted on EVERY call, each one committing a capture
        # whose diff against its parent is empty -- the same phantom-version
        # pollution of `get_recent_changes()` that `write_page()`'s no-op
        # guard exists to prevent, reintroduced here.
        # `_for_simple_rcs`, which folds `\r` as well as applying the
        # trailing-newline policy -- round 47. Reading the live file with
        # `newline=""` above keeps the author's real bytes for the
        # comparison; folding both sides through the SAME transform is
        # what makes a CRLF file that nobody has touched compare equal to
        # its own LF-canonical HEAD, instead of reporting drift on every
        # single call forever.
        if head is not None and head == _for_simple_rcs(live_content):
            return _CaptureOutcome("clean", live_witness)

        # Round 53. The settle check above refuses a file that MOVED under
        # the read; this announces the one it cannot see -- a file held
        # still, and still half-written. See that method for why this is a
        # log line rather than a refusal, and why here is the only place
        # the fact still exists.
        self._warn_if_the_capture_looks_torn(rel_path, caller, head, live_content)
        # Round 56. The pre-commit twin of the post-commit check just
        # below, and it has to be a separate method -- see its docstring
        # for why the wording stays this caller's rather than becoming
        # `UnstorableTextError`'s "rephrase your text", and for the C901
        # budget that keeps it out of an inline `if`.
        self._refuse_an_unstorable_capture(rel_path, caller, live_content, corruption_detail)
        rcs.commit(_without_cr(live_content), author=_CAPTURE_AUTHOR, log=_CAPTURE_LOG)
        # Same defense as `write_page()`'s own post-commit check, applied
        # to THIS commit: SimpleRCS's HEAD-detection bug (see that check's
        # extensive comment) can silently corrupt a commit whenever the
        # committed text contains a word ending in "...ver" immediately
        # followed by an "@mention" -- and this commit's content is the
        # PRE-EXISTING file content, not the caller's new input, so the
        # caller's own final check (which only ever compares its own
        # commit's round trip) cannot catch a corrupted capture at all. It
        # would proceed to overwrite (or unlink) the live file while the
        # "preserve what was there before" guarantee this whole mechanism
        # exists for had quietly failed, with the call still reporting
        # success (round 15). Failing loudly here, before the caller's own
        # commit and before the live file is touched, leaves that file at
        # its original content -- the corrupted capture commit itself
        # can't be rolled back (SimpleRCS has no such operation, the same
        # limitation the sibling checks document), but nothing else is lost
        # or silently misreported.
        if live_content.strip() and not rcs.checkout().strip():
            logger.error(
                "%s: capture commit for %r returned empty content from checkout() despite "
                "non-empty pre-existing input -- looks like SimpleRCS's HEAD-detection "
                "false-positive bug, aborting before the caller's own change is applied",
                caller,
                rel_path,
            )
            raise StorageCorruptionError(rel_path, corruption_detail)
        # Round 54. Until this line, a capture that SUCCEEDED said nothing
        # at any level -- every log record in this method belongs to a
        # branch that failed or declined -- so a `write_page()` that
        # committed somebody else's half-written bytes as a version and
        # then overwrote the rest of them left no trace outside the history
        # it had just written a false sentence into. Measured on the
        # ordinary intermittent importer (see the module docstring's
        # residual list): 10/10 trials lost the importer's whole output
        # with **0** records at INFO or above from anywhere in `moziwiki`.
        #
        # INFO, and not the WARNING/INFO split the two branches above use.
        # Those two split on whether the bytes are about to become
        # unrecoverable; here they are recoverable by construction -- they
        # are being committed as a version, which is the whole point of the
        # capture. A WARNING on every capture would fire on every honest
        # out-of-band edit, which is this storage's first-class supported
        # workflow -- by construction, since a capture is what an honest
        # out-of-band edit produces, and round 54 measured the nearest
        # alternative signal (one stat after the rename, given 50ms to
        # settle) firing 10/10 on an Obsidian-shaped save that landed 5ms
        # after the call and 10/10 on one that landed 30ms after. A guard
        # that cries wolf on the supported case is worse than the silence.
        # So this states a FACT -- what was committed, how big it was, and
        # what the call is about to do to the file it came from -- and
        # leaves the judgement to whoever reads it. It cannot distinguish a
        # torn capture from an honest edit, because nothing at this instant
        # can (see `_warn_if_the_capture_looks_torn()`); what it can do is
        # make the call that destroyed an import findable afterwards, which
        # was the half of round 53 that did not land.
        if caller in _CALLERS_THAT_DESTROY_THE_LIVE_FILE:
            logger.info(
                "%s: committed %d characters found at %r as an '%s' version before this call "
                "overwrites or removes that file -- if another program was part-way through "
                "writing it, this version is a prefix of that program's output and the rest is "
                "not recoverable from this page's history",
                caller,
                len(live_content),
                rel_path,
                _CAPTURE_AUTHOR,
            )
        else:
            logger.info(
                "%s: committed %d characters found at %r as an '%s' version -- this call leaves that file where it is",
                caller,
                len(live_content),
                rel_path,
                _CAPTURE_AUTHOR,
            )
        return _CaptureOutcome("captured", live_witness)

    def _head_meta(self, history_path: Path) -> dict:
        """Reads just the HEAD metadata. Caller must hold `_lock_for(rel_path)`."""
        try:
            # `.is_file()`, not the bare `.exists()` this originally shipped
            # with -- same fix _safe_exists() itself got in round 13, for
            # the identical reason: `history_path` can legitimately be a
            # *directory* rather than a file (writing a nested page like
            # "foo.md.srcs/something.md" via the normal write path creates
            # root/.srcs/foo.md.srcs/ as a real directory, to hold
            # "something.md.srcs" underneath it -- and a page can validly
            # be named "foo.md.srcs" itself too, no different from any
            # other name). `.exists()` alone can't tell files and
            # directories apart, so it returned True here for a directory,
            # and execution fell straight through to the unconditional
            # `SimpleRCS(str(history_path))` a few lines below -- which
            # opens the path directly and crashes with an uncaught
            # `IsADirectoryError` (not the `SimpleRCSCorruptionError` this
            # method already handles). Unlike `_safe_exists()` itself,
            # this doesn't re-raise as `StorageAccessError` on an OSError
            # -- see the `except OSError` branch right below, unchanged --
            # this method's own established philosophy is "supplement an
            # otherwise-fine page read/listing, never block it", so a
            # directory-collision here degrades to `{}` (treated as
            # "unknown metadata") the exact same way a genuinely-missing
            # history file already does, rather than raising anything at
            # all. Found auditing this in round 14: this was the one
            # remaining call site round 13's `_safe_exists()`/
            # `list_page_paths()` fixes for the identical directory-
            # collision bug class never reached, and because `_head_meta`
            # backs BOTH `read_page()` (a single page) and `list_pages()`
            # (the WHOLE wiki listing / sidebar, hit on nearly every
            # route), the crash here was strictly worse: one colliding
            # page broke the entire site's page listing, not just itself.
            if not stat.S_ISREG(_mode(history_path)):
                return {}
        except OSError:
            # Degrades to "no metadata" rather than raising a
            # StorageAccessError, for the same reason the
            # SimpleRCSCorruptionError branch below does -- this is only
            # ever used to supplement an otherwise-fine page read/listing,
            # not to answer "does this page's history exist" as a hard
            # requirement (found auditing this in round 10, alongside
            # StorageAccessError's introduction for every OTHER `.exists()`
            # call site in this class, where raising IS the right call).
            logger.warning("_head_meta: permission/OS error checking %s; treating as unknown", history_path)
            return {}
        # `rcs = None` first, not `rcs = SimpleRCS(...)` directly followed
        # by its own `try:` -- the constructor itself does real file I/O
        # (`open(content_or_path, mode)` inside simple_rcs's own
        # `__init__`) and can raise a bare OSError (a permission-denied
        # history file the `.is_file()` check above didn't catch --
        # that's a stat-only check, needing only directory search
        # permission, which can succeed even when the file's own read
        # permission is denied; or a TOCTOU removal between that check and
        # this open) -- found auditing this in round 20: the constructor
        # call used to sit OUTSIDE the try block below entirely, so this
        # exact OSError propagated straight past every layer of this
        # method's "always degrade to {}, never block an otherwise-fine
        # page read or whole-wiki listing" philosophy (see this method's
        # own docstring/comments above), crashing `read_page()` and, worse,
        # `list_pages()` (the WHOLE wiki listing) with a bare, unmapped
        # 500 -- the identical "one page's problem takes down the whole
        # listing" shape round 14's directory-collision fix above already
        # called out as strictly worse than a single-page failure.
        # `rcs = None` lets `finally` below tell "construction itself
        # failed, nothing to close" apart from "construction succeeded,
        # `rcs.log()` failed" without a second nested try.
        rcs = None
        try:
            rcs = self._open_history(history_path)
            entries = rcs.log(limit=1)
        except OSError:
            logger.warning("_head_meta: permission/OS error opening %s; treating as unknown", history_path)
            return {}
        except SimpleRCSCorruptionError:
            # ORDERED BEFORE the bare `except ValueError` below, and it has
            # to be -- found auditing this in round 47.
            # `SimpleRCSCorruptionError` SUBCLASSES `ValueError` (the
            # dependency says so itself: "Subclasses ValueError so existing
            # `except ValueError` callers keep working"), and Python matches
            # `except` clauses in source order, so with round 23's broader
            # clause first this one could never run at all -- its warning
            # was unreachable, and every corrupted-history case here was
            # logged as a generic "raised ValueError opening" instead. An
            # operator grepping for the corruption message found nothing,
            # and anyone giving this branch distinct behaviour later would
            # have found it silently had none. Every sibling method already
            # has the order right (`get_history()`, `get_version()`,
            # `diff_versions()`); `_head_meta` was the one place the round-23
            # clause was inserted above it instead of below.
            #
            # Degrades to "no metadata" (same as history_path not existing,
            # handled above) rather than raising: unlike get_version()/
            # get_history()/diff_versions() -- whose entire purpose IS the
            # historical data, so corruption there means the request
            # genuinely can't be fulfilled -- this is only ever used to
            # supplement an otherwise-fine page read (read_page()'s content
            # comes straight from the live .md file, not from history) or a
            # whole-wiki listing (list_pages()). Losing metadata for one
            # page shouldn't block reading that page's actual content or
            # break the listing for every other page -- callers already
            # treat `{}`/missing keys as "unknown" via the `meta.get(key)
            # or default` pattern (see read_page/write_page/get_history/
            # get_version's own comments on why `or`, not the dict's
            # built-in default-on-missing-key behavior).
            logger.warning("_head_meta: SimpleRCS reported corrupted history for %s; treating as unknown", history_path)
            return {}
        except ValueError:
            # SimpleRCS's own constructor does real v2-header parsing and
            # raises a bare ValueError (neither SimpleRCSCorruptionError --
            # handled above, and now genuinely reachable -- nor OSError) for
            # a malformed header it can't make sense of, e.g. a `hash_algo=`
            # value hashlib doesn't recognize (found auditing this in round
            # 23). A realistic way a .srcs file can reach this state: a
            # hand-restored backup, a file migrated in from elsewhere, or a
            # crash mid-write leaving a torn header line -- the same
            # "expected, not contrived" scenarios this module's own comments
            # already treat as real elsewhere. Degrades to "no metadata" for
            # the same reason the SimpleRCSCorruptionError branch above
            # does -- this method's entire philosophy is "supplement an
            # otherwise-fine page read or whole-wiki listing, never block
            # it".
            logger.warning("_head_meta: SimpleRCS raised ValueError opening %s; treating as unknown", history_path)
            return {}
        finally:
            # `rcs` can still be `None` here -- the `except OSError` branch
            # above returns before reaching this `finally` on a
            # construction failure, but a DIFFERENT, unanticipated
            # exception type from the constructor (not OSError) would
            # propagate through this `finally` with `rcs` still unset;
            # guarding avoids `_close(None)` crashing on top of that.
            if rcs is not None:
                try:
                    self._close(rcs, str(history_path))
                except StorageAccessError:
                    # `_close()` can now raise StorageAccessError on a
                    # close-time flush failure (round 24, see its own
                    # docstring) -- caught and degraded here, not let
                    # through: an exception raised inside `finally`
                    # overrides any `return {}` an `except` branch above
                    # already decided on, which would otherwise defeat
                    # this method's entire "always degrade, never block
                    # an otherwise-fine page read or whole-wiki listing"
                    # philosophy (every OTHER failure mode in this method
                    # already degrades; this is the one call that
                    # naturally runs in `finally`, after that decision has
                    # already been made, so it needs its own explicit
                    # guard rather than inheriting an `except` branch's).
                    logger.warning(
                        "_head_meta: failed to close history file handle for %s; treating as unknown",
                        history_path,
                    )
                    entries = []
        if not entries:
            return {}
        if _log_has_corrupted_entry(entries):
            # Found auditing this in round 29: every OTHER method in this
            # class that peeks at HEAD metadata (write_page()'s and
            # delete_page()'s own pre-commit peeks, get_history(),
            # get_version(), diff_versions()) checks for SimpleRCS's
            # documented HEAD-detection false-positive corruption
            # signature (an entry with blank `author` AND blank `date`,
            # per `_log_has_corrupted_entry()`'s own docstring) and
            # refuses to trust it -- this method was the sole exception.
            # `_head_meta()` backs BOTH `read_page()` (every single-page
            # GET) and `list_pages()` (GET /pages, the sidebar on every
            # HTML page, and get_recent_changes()) -- so a page whose HEAD
            # entry is already corrupted (durably persisted: the
            # corrupting delta is committed BEFORE write_page()'s own
            # post-commit round-trip check can abort the request that
            # caused it -- SimpleRCS has no "undo last commit") used to
            # keep returning a normal 200 with a `version`/`ETag` value
            # taken straight from the corrupted entry, no warning
            # anywhere -- while a client that faithfully echoed that exact
            # value back as `If-Match` on its next write hit write_page()'s
            # OWN corruption check, which unconditionally rejects it
            # regardless of what If-Match said: a confusing dead end,
            # since the client has no way to know the version it copied
            # from a completely successful-looking GET was the very same
            # poisoned value the server was refusing to honor. Degrading
            # to "unknown metadata" here instead (the exact same
            # "supplement an otherwise-fine page read/listing, never
            # block it" philosophy this method already applies to every
            # other failure mode above) means a corrupted page instead
            # reads with an empty version/ETag/author/date -- matching
            # this API's own existing "live file present, no history yet"
            # shape (read_page()/GET already report `version=""` for
            # that case) -- rather than surfacing a version no write can
            # ever actually satisfy.
            logger.warning(
                "_head_meta: HEAD entry for %s looks corrupted (blank author and date) -- "
                "likely SimpleRCS's HEAD-detection false-positive bug, treating as unknown",
                history_path,
            )
            return {}
        return entries[0]

    @staticmethod
    def _refuse_if_hard_linked(fs_path: Path, rel_path: str, *, what: str = "live file") -> None:
        """Refuses to proceed if `fs_path` currently has more than one
        POSIX hard link (`st_nlink > 1`) -- found auditing this in round
        23. `_normalize_rel_path()`'s round-21 canonicalization closes the
        "two names, one physical file" hazard for SYMLINK aliases (via
        `Path.resolve()`, which follows symlinks) -- but a hard link is a
        second directory entry sharing the same inode with no symlink
        (and therefore no traversal step) involved at all, so it's
        completely invisible to `.resolve()`. Left unchecked, two
        hard-linked names get two independent `_lock_for()` locks (no
        mutual exclusion), two independently-diverging `.srcs` histories,
        and `_atomic_write()`'s rename-based replace silently BREAKS the
        hard link on the first write through either name -- each name
        left with its own file and its own history, permanently diverged,
        with no error or conflict raised anywhere (verified directly: two
        concurrent unconditional writes through two hard-linked names both
        "succeed" with completely different final content on each name).

        Called as the very first thing write_page()/delete_page() do
        after confirming the live page exists, before any SimpleRCS
        commit or `_atomic_write()` call -- refusing loudly here, before
        anything is mutated, turns what would otherwise be silent,
        undetected data corruption into a safe, clear rejection instead.
        This can't distinguish "hard-linked to another page elsewhere
        under WIKI_ROOT" from "hard-linked to some unrelated file outside
        WIKI_ROOT the admin doesn't care about" (an `os.stat()` inode
        count alone carries no path information) -- an acceptable
        false-positive in exchange for never silently corrupting a page a
        client didn't realize was hard-linked; an admin can always break
        the unrelated external hard link if it blocks a legitimate edit.
        Best-effort: a stat() failure here (TOCTOU removal, permissions)
        is deliberately swallowed rather than raised -- the write/delete's
        own subsequent I/O will surface that same failure through its
        already-established error handling regardless.

        `what` (round 27): a short description of which file `fs_path` is,
        embedded in the log/error message, since this method is called for
        BOTH the live `.md` file (the original, round-23/24 use) AND the
        `.srcs` history file (round 27 -- see the call sites in
        write_page()/delete_page() that pass `history_path`). The history
        file needed the identical protection this method already gave the
        live file: `SimpleRCS.commit()` rewrites `.srcs` via
        `seek()`+`write()`+`truncate()` on the SAME open file handle/inode
        -- genuine in-place mutation, not `_atomic_write()`'s rename-based
        replace -- so a hard-linked `.srcs` file is actually WORSE off
        than a hard-linked `.md` file once mutated: `_atomic_write()`'s
        rename merely breaks the hard link going forward (each name ends
        up with its own complete, uncorrupted file), whereas an in-place
        truncate+rewrite can expose a genuinely torn/partial write to
        every other name sharing that inode, and all names remain the
        SAME inode afterward, permanently sharing every future mutation
        with no lock coverage on the other name's own access path. A
        completely realistic, non-contrived trigger: an admin running
        `rsync -a --link-dest=/backup/prev /wiki_root/ /backup/current/`
        (a standard incremental-backup pattern) hard-links everything
        under `WIKI_ROOT`, `.srcs/` included, not just the live `.md`
        files -- the very next edit to any backed-up page would otherwise
        silently corrupt the backup's history file in place (and vice
        versa), with no `StorageCorruptionError`, no log line, and no
        indication anywhere that it happened.
        """
        try:
            hard_linked = fs_path.stat().st_nlink > 1
        except OSError:
            return
        if hard_linked:
            logger.error(
                "refusing to write/delete %r: its %s has multiple hard links (st_nlink > 1), "
                "which would silently defeat this class's per-page locking/history guarantees",
                rel_path,
                what,
            )
            raise StorageCorruptionError(
                rel_path,
                f"this page's {what} is hard-linked from another location on disk and cannot be "
                "safely written to or deleted -- contact an administrator to resolve the hard link first",
            )

    @staticmethod
    def _atomic_write(
        path: Path,
        content: str,
        rel_path: str,
        *,
        witness: _LiveFileWitness | None = None,
        committed_version: str = "",
    ) -> None:
        tmp_path = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex}")
        try:
            # `write_text()` moved INSIDE this try block -- found auditing
            # this in round 26: the round-22 cleanup below was written on
            # the explicit assumption that "`write_text()` ... already
            # durably wrote `tmp_path` to disk by the time `replace()` can
            # fail", i.e. that `write_text()` itself can't fail. False:
            # ENOSPC (disk full mid-write), a permission/ACL flap on the
            # containing directory, or a transient I/O error on a synced/
            # network mount (the exact class of failure this module
            # elsewhere treats as real and expected for every other
            # filesystem touchpoint) can all raise OSError out of
            # `write_text()` after it has already partially written
            # `tmp_path` -- and until this fix, that specific failure
            # propagated straight out of this method, bypassing the
            # cleanup below entirely and leaking the partially-written
            # orphan exactly like the sibling failures this except block
            # was built to clean up after.
            # Created via `os.open()` with an explicit, restrictive 0o600
            # mode -- NOT `tmp_path.write_text()`'s plain `open(path, "w")`,
            # which creates a brand-new file under the process's default
            # umask (typically 0o644, world-readable) -- found auditing
            # this in round 38. Round 28's fix a few lines below already
            # guarantees `tmp_path` ends up matching an EXISTING
            # destination's real permission bits before the rename, but it
            # only ever ran AFTER the content was already fully written --
            # so for the exact "admin `chmod 600 sensitive.md`" scenario
            # that fix's own comment describes, the brand-new content sat
            # on disk under the far more permissive default mode for the
            # entire duration of the write (up to this app's own 20MB
            # content cap), readable by any other local user with read
            # access to the containing WIKI_ROOT directory but deliberately
            # NOT to `sensitive.md` itself -- exactly the access `chmod 600`
            # was set up to deny. `os.open(..., 0o600)` sidesteps this
            # entirely: POSIX ANDs the requested mode with `~umask`, so an
            # explicit 0o600 request can only ever come out AT MOST as
            # permissive as 0o600 (owner read/write only) regardless of the
            # process's actual umask -- there's no window where the content
            # is briefly more exposed than the safest case this method ever
            # produces.
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
                tmp_file.write(content)
            # `_refuse_if_hard_linked()` re-checked HERE, immediately
            # before the actual rename -- not earlier in write_page(),
            # where it used to run right after the SimpleRCS commit/
            # checkout/log round trip (real file I/O, not instantaneous)
            # instead of right before this method's own mutating step --
            # found auditing this in round 24: a hard link created by
            # something OUTSIDE this class's API (an external `ln`, a
            # backup tool, rsync --link-dest -- this class's own per-page
            # lock never covers a process that doesn't go through this API
            # at all) during that earlier window was completely invisible
            # to a check that already ran and passed. This doesn't fully
            # close the gap (nothing can, short of an OS-level advisory
            # lock spanning the whole request -- real, disproportionate
            # scope for a POC) but it shrinks the window to the absolute
            # minimum this architecture allows: everything between this
            # `stat()` and the `replace()` syscall two lines below.
            if stat.S_ISREG(_mode(path)):
                LocalFileStorage._refuse_if_hard_linked(path, rel_path)
                # Preserves the destination's existing POSIX permission
                # bits onto `tmp_path` before the rename -- found auditing
                # this in round 28. `tmp_path` above is created at 0o600
                # (round 38, see the comment on `os.open()` above) --
                # completely independent of whatever mode the file actually
                # being replaced had -- and since `tmp_path.replace(path)`
                # below swaps the new inode in wholesale (standard POSIX
                # rename semantics, not a content overwrite), any
                # non-default permission an admin (or another tool) had
                # deliberately set on an existing page -- e.g.
                # `chmod 600 sensitive.md` to restrict a page to only the
                # wiki-serving user, or conversely `chmod 644` to make an
                # already-0600 page group-readable again -- would otherwise
                # get silently reset on the very next edit made through
                # `write_page()`, with no warning, log line, or way for the
                # caller to know it happened. Real, not hypothetical, given
                # this module's own repeatedly-stated design goal of pages
                # being "a real filesystem... friendly to being opened
                # directly in an editor" and directly admin-managed.
                # Best-effort: a stat()/chmod() failure here (TOCTOU
                # removal, permissions) is logged and swallowed, not
                # raised -- losing the OLD mode is a strictly smaller
                # problem than blocking the write itself over it, and the
                # write's own subsequent I/O will surface any genuine
                # access problem through its already-established error
                # handling regardless.
                try:
                    tmp_path.chmod(stat.S_IMODE(path.stat().st_mode))
                except OSError as exc:
                    logger.warning(
                        "_atomic_write: could not preserve existing permission bits for %r: %s",
                        rel_path,
                        exc,
                    )
            else:
                # No existing destination to inherit a mode from (this is a
                # brand-new page) -- widen `tmp_path` back out from the
                # 0o600 it was created at to the conventional default file
                # mode (0o644: owner read/write, group/other read-only)
                # instead of silently leaving every new page locked to
                # owner-only forever, which nothing before this round-38
                # fix ever did and nothing about this app asks for as a
                # default. This deliberately does NOT try to reproduce the
                # caller process's actual umask -- there is no race-free way
                # to read it (`os.umask()` is a global, process-wide
                # get-AND-set with no read-only variant; briefly changing it
                # here could alter the mode of an unrelated file another
                # thread happens to be creating via a plain `open()` at the
                # exact same moment) -- 0o644 matches what the overwhelming
                # majority of systems' default umask (022) already
                # produces, and no part of this codebase has ever treated
                # umask-fidelity for brand-new pages as a deliberate
                # feature (only round 28's *existing*-file-mode preservation
                # above is). Same best-effort log-and-continue as above.
                try:
                    tmp_path.chmod(0o644)
                except OSError as exc:
                    logger.warning(
                        "_atomic_write: could not set default permission bits for %r: %s",
                        rel_path,
                        exc,
                    )
            # The LAST thing before the rename, and deliberately after the
            # hard-link re-check and the mode-preserving `stat()` above --
            # round 51. `witness` is the identity of the file
            # `_capture_out_of_band_content()` actually read, taken by
            # `os.fstat()` on its own descriptor. Everything between that
            # read and this rename is real I/O -- the capture's
            # `checkout()`/`commit()`/verify, the caller's SimpleRCS round
            # trip and its two corruption checks, `mkdir`, this method's own
            # `os.open()`+write+chmod -- and it is not an edge of the
            # operation, it IS most of it: measured on this machine over
            # three runs of 200 calls each, the whole `write_page()` call
            # runs 0.64-1.34ms at 1 KB, 0.95-1.67ms at 13 KB and 2.42-3.50ms
            # at 92 KB (the real vault's largest page), nearly all of it
            # inside that interval. An external save landing anywhere
            # in it -- Obsidian's autosave, `rsync`, Dropbox, a `cat >` or an
            # importer -- was captured by nothing and then silently discarded
            # by this rename. Nothing afterwards could tell: the rename
            # erases the drift, so `reconcile()` reports nothing captured,
            # `external_changes()` (scoped to orphaned history) reports
            # nothing, and `get_recent_changes()` shows an ordinary edit.
            #
            # What the check SEES is decided by `_LiveFileWitness`, whose
            # docstring carries the measurements: round 51's `stat()` form
            # missed three of the four external-writer shapes measured in the
            # shipped container on ext4, up to 50 edits destroyed out of 50
            # injected. A same-length in-place rewrite is not exotic -- it is
            # a checkbox toggle or a typo fix written by anything that opens
            # the page rather than replacing it.
            #
            # The content comparison costs one bounded re-read of the live
            # file -- see `_LiveFileWitness` for the measured cost, single-
            # digit percent of the call at every page size.
            #
            # Re-stating the witness here narrows the exposure to this
            # method's own read->`replace()` gap, which is as far as it can
            # go: POSIX has no compare-and-rename, so the residual can never
            # reach zero. That gap measured a median of 0.4-0.8us (worst
            # single observation 15.9us) over 201 calls per page size in each
            # of three runs. On a mismatch the honest move is
            # not to rename. The external edit stays exactly where it is on
            # disk, which is where the next `write_page()`/`reconcile()`
            # captures it by the ordinary rule -- nothing is lost -- and the
            # caller is told its own edit did not land on disk, which is the
            # part that was impossible before. See `LiveFileChangedError`.
            if not _live_file_unchanged(path, witness):
                logger.error(
                    "_atomic_write: the live file for %r was replaced by something outside this API "
                    "after its content was captured and before this write's rename -- refusing the "
                    "rename so that out-of-band edit survives on disk; the live file was NOT "
                    "overwritten, but this write's commit (version %r) is already durable in the "
                    "page's history, so .srcs and .md are now out of sync for this page until the "
                    "next write or reconcile()",
                    rel_path,
                    committed_version,
                )
                # The message says what is true of BOTH halves -- round 52.
                # It used to say only "your edit was NOT applied", which is
                # true of the live file and false of the history: `write_page()`
                # commits ~180 lines above this call, SimpleRCS has no undo
                # (see that method's own `except StorageCorruptionError`
                # branch), so by the time this fires the caller's content is
                # already a durable version at HEAD, attributed to the caller,
                # at the top of `get_recent_changes()`. A client told its edit
                # did not happen and then shown its own edit as the current
                # version has no way to tell which statement to believe.
                #
                # The remedy names `read_page`, not "reload the page":
                # `mcp_server._as_tool_error()` passes this text through
                # verbatim and an agent has no page to reload -- the same
                # standard `CompositionTwinError` is already held to (see
                # `test_the_composition_twin_remedy_names_a_surface_an_mcp_agent_actually_has`).
                raise LiveFileChangedError(
                    rel_path,
                    "another program saved this page while your edit was being written -- the file "
                    "on disk still holds THAT change, not yours"
                    + (
                        f", though your edit was recorded in this page's history as version {committed_version}"
                        if committed_version
                        else ""
                    )
                    + "; re-read the page (read_page, or GET /pages/<path>) and re-apply your edit "
                    "on top of what is there now",
                )
            tmp_path.replace(path)  # atomic rename on POSIX filesystems
        except (OSError, StorageCorruptionError):
            # Found auditing this in round 22 (and extended in round 26 to
            # also cover `write_text()`'s own failure, see the comment
            # above): once `tmp_path` might exist on disk -- whether fully
            # written, partially written, or (per round 26) not created at
            # all if `write_text()` failed on its very first internal
            # write -- every caller's own `except OSError` handling
            # (write_page's, documented at length) discusses the resulting
            # .srcs/.md desync, but none of them ever cleaned up THIS temp
            # file, which has no `.md` suffix so `list_page_paths()`'s
            # `rglob("*.md")` never surfaces it anywhere in the app (GET
            # /pages, the sidebar, etc.) -- an orphan invisible to any
            # admin using only this app's own UI/API. Every retry of a
            # write that keeps failing the same way (an entirely natural
            # client reaction to seeing an error) left ANOTHER orphan
            # behind: unbounded disk growth from ordinary, non-malicious
            # use, not a single leaked handle. Best-effort cleanup here
            # (`missing_ok=True` handles the case where `write_text()`
            # itself never got far enough to create the file at all), then
            # re-raise the ORIGINAL exception unchanged (via a bare
            # `raise`, not `from` a new one) -- a failure to clean up the
            # orphan is a secondary problem next to the real error the
            # caller needs to see and handle. `StorageCorruptionError`
            # added in round 24 alongside the hard-link re-check just
            # above -- the identical orphaned-temp-file hazard applies to
            # it exactly as much as to a bare OSError from `replace()`.
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.error("_atomic_write: failed to remove orphaned temp file %s: %s", tmp_path, cleanup_exc)
            raise

    # -- WikiStorage ------------------------------------------------------

    def list_page_paths(self) -> list[str]:
        return self._list_vault_paths(
            matches=_is_page_filename,
            caller="list_page_paths",
            # Pages are the only thing with a `.srcs` history, so only this
            # entry point pays for the history-tree check -- see the block
            # inside `_list_vault_paths()`.
            check_history=True,
        )

    def list_asset_paths(self) -> list[str]:
        """Every non-`.md` file in the Vault, under the same visibility rules as pages.

        The Vault is wider than the page set -- images, PDFs, anything a
        person drops in next to their notes -- and until this method existed
        nothing in the storage layer could enumerate that. Orphan detection,
        the embed resolution index, and Vault size accounting all need the
        same list, so it is taken once here rather than three times by three
        callers with three slightly different ideas of what counts.

        "Asset" is defined as the exact complement of "page": every file the
        walk finds is one or the other, never both and never neither. That
        keeps this honest about files the page listing quietly drops for
        reasons unrelated to being an attachment -- a `README.MD` (the page
        suffix test is case-sensitive) is invisible as a page today, and
        showing up here as an unreferenced file is strictly better than
        staying invisible in both listings.

        Deliberately NOT on the `WikiStorage` ABC, matching
        `resolve_readable_path()`: attachments have no place in the page
        contract, and a backend that stores pages somewhere other than a
        filesystem has no obvious answer for what an attachment even is.

        Unlike `list_page_paths()` this does not require the history tree to
        be usable. Attachments are not version-controlled (SPEC section 4.10
        D10), so a broken `.srcs` says nothing about whether this answer is
        correct -- and refusing to list attachments because page history is
        misconfigured would be a failure in the wrong direction: the orphan
        sweep is exactly the kind of thing worth still being able to run
        when something else is wrong.
        """
        return self._list_vault_paths(matches=_is_asset_filename, caller="list_asset_paths", check_history=False)

    def unresolved_assets(self, content: str) -> list[str]:
        """Attachment embeds in `content` that name no real file. See the ABC.

        The false negative section 4.8 opened while closing a false positive.
        Skipping every `![[image.png]]` stopped `check_links` from calling
        working images broken -- and in the same motion made a genuinely
        missing one invisible everywhere. Nothing else catches it either: a
        browser draws a broken image and says nothing, and a reader who has
        never seen the picture cannot tell it is supposed to be there.

        Resolves through the same `resolve_asset_path()` the renderer uses,
        against the same index, so the two RESOLVE identically -- an agent's
        whole reason to call this tool is that it cannot see the rendered
        page, and a checker with its own idea of what resolves would send it
        chasing links the renderer draws perfectly well.

        Identical resolution is not identical outcome, and the gap is worth
        naming. When resolution fails the renderer falls back to the literal
        `/assets/<target>` (SPEC section 4.10 step 2), and that URL can still
        reach a real file the LISTING deliberately omits -- an in-vault
        symlink alias, dropped by the round-21 duplicate guard this listing
        inherits. Such an embed is reported here and displays fine. The same
        asymmetry has existed on the page side since round 21 (`[[mirror]]`
        reports unresolved while `GET /wiki/mirror.md` serves it), so this is
        the page rule applied consistently rather than a new wrinkle.

        A target ambiguous BY BASENAME is reported, and reported as
        unresolved, because that is exactly what it is: D4 has the renderer
        refuse to pick between two same-named attachments, so the embed
        renders broken and saying so is the honest description of what the
        reader gets. Ambiguity between two paths that differ only in Unicode
        COMPOSITION is reported the same way, for the same reason. This
        paragraph said the opposite -- "NOT caught, the exact-path rung takes
        the first match" -- until round 50 re-read the resolver it documents:
        `build_target_index()` NFC-normalizes its keys, so an NFC and an NFD
        spelling of one filename land under ONE key with TWO candidates, and
        `resolve_asset_path()` now returns None for an exact-path match with
        more than one candidate rather than the first of them (its own
        comment calls returning the first "the SILENT PICK D4 exists to
        forbid, reached through a spelling rather than through two folders").
        Both rungs refuse, so both spellings are reported here. The gap this
        sentence used to name -- live on a composition-preserving filesystem
        such as the ext4 deployment target, unreachable on macOS/APFS, which
        folds the pair -- is closed, and a reader must not go build a second
        detector for it or discount a clean answer on a twin-bearing vault.

        Targets are NFC-normalized and deduplicated, matching the graph's
        handling of unresolved page targets -- two spellings of one filename
        in different Unicode compositions are one missing file, not two, and
        this wiki's own Korean filenames make that a live case rather than a
        contrived one.

        No `path` parameter, unlike `unresolved_links()`. That one takes it
        so a page can link to itself before it exists; an attachment embed
        has no equivalent -- a page is never its own image.
        """
        index = markup.build_target_index(self.list_asset_paths())
        unresolved: list[str] = []
        seen: set[str] = set()
        for link in markup.extract_wikilinks(content):
            if not markup.is_asset_embed(link):
                continue
            if markup.resolve_asset_path(link.target, index) is not None:
                continue
            normalized = unicodedata.normalize("NFC", link.target)
            if normalized not in seen:
                seen.add(normalized)
                unresolved.append(normalized)
        return unresolved

    def _embed_source_for_scan(self, budget: list[int]) -> Callable[[str], str | None]:
        """The page reader transclusion needs while scanning ONE page.

        Mirrors `routers/views.py`'s `_embed_source`, with a budget it does not
        need. Called outside any page lock -- `orphaned_assets` releases the
        lock before rendering, and a page that transcludes itself would
        otherwise deadlock on a non-reentrant `threading.Lock`.

        BUDGETED across the whole scan -- `budget` is a one-element list the
        caller shares between pages. The `_MAX_ORPHAN_RENDER_BYTES` gate weighs
        a page's OWN bytes and stopped bounding anything the moment
        transclusion was switched on, because embedded notes are read here
        rather than by the scan loop. Measured before this: a 605-byte vault
        took 2.3 seconds on an unauthenticated GET, and a per-page cap still
        left the total scaling with page count. Exhaustion RAISES rather than
        returning `None` the way an unreadable note does -- that one leaves an
        in-place notice in a page the scan still counts as complete, which is
        the wrong answer for a budget overrun. See `_EmbedBudgetSpent` for why
        that distinction is the difference between an honest answer and a
        silently wrong one (this docstring claimed the `None`-and-notice
        behaviour for exhaustion too, in the sentence right before the one
        contradicting it -- found auditing that in round 47).

        Checked against the file's SIZE before ever reading it (round 46), via
        the same `_stat_size_or_none()` helper
        `_read_page_content_within_aggregate_budget()` uses for the identical
        aggregate-budget check -- see that helper's own docstring. Before
        this, the `budget[0] <= 0` check only ever looked at what PREVIOUS
        reads had spent, with nothing bounding THIS read's own size: a single
        oversized embedded note -- this module's own docstring already treats
        a page placed directly on disk, bypassing `write_page()`'s ~20MB cap
        entirely, as a first-class scenario -- was read whole into memory
        before the decrement (which only ran AFTER the read) ever got a
        chance to notice the overrun, defeating the entire 8MB budget in one
        call regardless of how little of it was left.

        The `stat()` and the `read_page()` a few lines down are NOT one
        atomic operation -- this method runs with no lock held (see above),
        so a concurrent write growing the same page between the two could
        still let an over-budget read through. Left open deliberately: the
        worst case is exactly what this method already tolerated before this
        fix existed for every OTHER page (the budget going slightly negative
        for one read), not a new failure mode, and closing it needs either
        holding this page's lock across both calls -- `read_page()` already
        acquires that SAME lock internally, so nesting a second acquisition
        around it would deadlock on the non-reentrant `threading.Lock` -- or
        re-implementing `read_page()`'s own error handling inline the way
        `_read_page_content_within_aggregate_budget()` does. Worth revisiting
        if that budget ever needs to be adversarially tight rather than
        best-effort.
        """

        def read(path: str) -> str | None:
            if budget[0] <= 0:
                raise _EmbedBudgetSpent
            file_size = self._stat_size_or_none(self._page_fs_path(path))
            if file_size is not None and file_size > budget[0]:
                raise _EmbedBudgetSpent
            try:
                content = self.read_page(path).content
            except (
                InvalidPagePathError,
                PageEncodingError,
                StorageCorruptionError,
                StorageAccessError,
            ):
                # Page-level, matching `routers/views.py`'s `_embed_source` and
                # `read_page`'s own contract, which calls a permission error on
                # ONE file a page-level problem. This embed cannot be read; the
                # renderer shows that in place.
                #
                # Deliberately NOT `PageNotFoundError` (round 46) -- unlike the
                # fresh listing `PAGE_LEVEL_READ_ERRORS` classifies for (see
                # `alias_index()`), `path` here only ever reaches this call
                # after `resolve_target_path()` already matched it against THIS
                # SCAN's pre-render `page_index` snapshot; a target that never
                # existed is handled earlier, by `_embed_source_body`'s separate
                # "Page not created yet" branch, and never reaches `read()` at
                # all. A `PageNotFoundError` here can therefore only mean the
                # page EXISTED at snapshot time and vanished since -- the
                # identical delete/rename race the outer scan loop already
                # guards against by marking a vanished page unscanned (see
                # `orphaned_assets()`'s own loop). Swallowing it here would
                # repeat, for an EMBEDDED page, exactly the silent miss that
                # outer-loop fix was built to close for a HOST page: this host
                # would "succeed" and never be marked unscanned, quietly losing
                # every reference the vanished note held.
                #
                # Deliberately NOT `WikiStorageError`, which would also swallow
                # `StorageMisconfiguredError`: a deployment-level failure caught
                # here would let the host page
                # render "successfully" while missing every reference the
                # embedded note holds, and be reported `complete: true`. Left
                # to propagate, it aborts the render and the page is honestly
                # marked `unscanned` -- the same reasoning
                # `_assets_reachable_from` spells out for its own except.
                return None
            budget[0] -= len(content.encode("utf-8"))
            return content

        return read

    def _asset_identity_map(self, asset_paths: list[str]) -> dict[tuple[int, int], set[str]]:
        """`(st_dev, st_ino)` -> the listed asset paths that are that file.

        Identity, not string equality, is what "in use" means for orphan
        detection. A reference keeps a file alive if the URL the renderer emits
        can REACH it, and reachability is a filesystem question rather than a
        string one: an in-vault symlink alias and a case-only difference on a
        case-insensitive volume both serve real bytes through `/assets/*` while
        matching no key in the target index. Asking the filesystem the same
        question the serving route asks it is the only way those two agree.

        A set per key because two listed paths can be hard links to one inode,
        and a reference to either has to keep both alive.
        """
        identity: dict[tuple[int, int], set[str]] = {}
        for asset_rel in asset_paths:
            try:
                stat_result = (self.root / asset_rel).stat()
            except OSError:
                continue
            identity.setdefault((stat_result.st_dev, stat_result.st_ino), set()).add(asset_rel)
        return identity

    def _assets_reachable_from(self, candidate: str, identity: dict[tuple[int, int], set[str]]) -> set[str]:
        """Which listed assets `GET /assets/<candidate>` would actually serve.

        Goes through `resolve_readable_path()` -- the very function
        `routers/assets.py` uses -- so this cannot answer differently from the
        route. Every failure is an empty set: a path the route would reject is
        a path that reaches nothing, which is exactly what the caller needs to
        know.
        """
        # `normpath` first: a browser applies RFC 3986 remove_dot_segments
        # before it ever sends the request, so `/assets/notes/../a/x.png` IS
        # served -- while `_normalize_rel_path()` rejects an interior `.`/`..`
        # segment outright. Without this the two disagree and the file is
        # called an orphan while the reader is looking at it. A LEADING `..`
        # survives `normpath` and is still rejected, which is correct: that URL
        # normalizes outside `/assets/` in the browser too, so the embed really
        # is broken.
        try:
            fs_path = self.resolve_readable_path(posixpath.normpath(candidate))
            if not stat.S_ISREG(_mode(fs_path)):
                return set()
            stat_result = fs_path.stat()
        except (InvalidPagePathError, OSError, ValueError):
            # ONLY path-level rejection is an empty answer. A deployment-level
            # failure -- `StorageMisconfiguredError`/`StorageAccessError`, e.g.
            # a separately-mounted `.srcs` vanishing mid-scan -- must propagate:
            # swallowing it here reports EVERY attachment as an orphan with
            # `complete: true`, while every other route on the same broken
            # storage correctly 500s. `complete` cannot catch it either,
            # because reading page bodies never touches the history tree.
            return set()
        return identity.get((stat_result.st_dev, stat_result.st_ino), set())

    def _render_for_scan(self, content: str, page_path: str, ctx: _ScanContext) -> str | None:
        """The page as a reader would receive it, or None if it could not be produced.

        None is the caller's signal to mark the page `unscanned`. Three ways to
        get there, and each has to be one of them rather than a quiet empty
        answer: the page is too large to be worth rendering, transclusion has
        used up its scan-wide budget, or the render raised. In every case some
        of this page's references were never seen.
        """
        if len(content.encode("utf-8")) > _MAX_ORPHAN_RENDER_BYTES:
            logger.warning(
                "orphaned_assets: %r is larger than %d bytes; skipping its render, so its references are incomplete",
                page_path,
                _MAX_ORPHAN_RENDER_BYTES,
            )
            return None
        try:
            return render.render_page_html(
                markup.split_frontmatter(content)[1],
                ctx.known_paths,
                embed=render.embed_context(ctx.embed_source, _MAX_ORPHAN_EMBED_EXPANSIONS),
                alias_index=ctx.alias_index,
                prebuilt_indexes=(ctx.page_index, ctx.asset_index),
            )
        except render.EmbedExpansionsExhausted:
            logger.error(
                "orphaned_assets: %r expanded more than %d embeds; the rest were not rendered, so "
                "the report is INCOMPLETE",
                page_path,
                _MAX_ORPHAN_EMBED_EXPANSIONS,
            )
            return None
        except _EmbedBudgetSpent:
            logger.error(
                "orphaned_assets: transclusion budget (%d bytes) spent while rendering %r; this page and every "
                "page after it lose their embedded references, so the report is INCOMPLETE",
                _MAX_ORPHAN_EMBED_BYTES,
                page_path,
            )
            return None
        except Exception:  # noqa: BLE001 -- degrade, never abort the whole report or lie about it
            logger.exception("orphaned_assets: could not render %r; its references are incomplete", page_path)
            return None

    def _asset_references_in(self, content: str, page_path: str, ctx: _ScanContext) -> tuple[set[str], bool]:
        """Listed assets one page's content keeps alive, by every syntax that works.

        RENDERS the page and reads the URLs it emits. That is the primary
        source, and the reason this method is no longer a list of syntaxes
        somebody has to remember: whatever the renderer draws, a browser
        fetches, and orphan detection needs precisely that set. Four review
        rounds established the alternative empirically -- eleven distinct ways
        a referenced file reached the deletion list, every one a spelling the
        extractor did not know about, three of them introduced by the fixes for
        the previous two.

        Two things rendering alone cannot answer, so they are unioned in:

        - an AMBIGUOUS target. D4 has the renderer refuse to choose between two
          same-named attachments, so it emits a literal `/assets/dup.png` that
          reaches neither file. Rendering therefore reports "no reference"
          about two files a page is actively using, which is the exact trap
          this report exists to avoid. `asset_candidates()` marks every
          candidate.
        - text the renderer deliberately does NOT emit, such as a destination
          inside a code fence. `extract_asset_urls()` still sweeps the raw text
          for those. Over-retention, which is the harmless direction.

        RENDERS THE PAGE THE READER GETS, with the same arguments
        `routers/views.py` uses -- transclusion context AND the alias index.
        Both have cost a file. Without transclusion a host page shows a link
        where the reader sees an embedded note, and
        a RELATIVE destination inside that note resolves against the note's own
        URL rather than the host's -- so an image the reader is looking at on
        the host page is reported unreferenced. The scan has to draw the page
        the reader actually gets, not a cheaper approximation of it.

        A URL the vault does not list verbatim falls back to the SERVING path,
        because `/assets/*` resolves symlink aliases and case-insensitive
        spellings no string comparison here would match.

        Returns `(references, rendered)`. A page whose render RAISES still
        contributes whatever the raw-text sweeps found, but reports
        `rendered=False` so the caller can mark it unscanned. Both halves of
        that matter: letting one unrenderable page abort the whole request
        would take the report down over a single bad file, and silently
        treating a failed render as "no references here" would put every
        attachment that page uses on a deletion list. Degrade, and say so.
        """
        referenced: set[str] = set()
        html = self._render_for_scan(content, page_path, ctx)
        rendered_ok = html is not None
        if html is not None:
            for url in markup.extract_rendered_asset_urls(html, page_path):
                self._note_asset_reference(url, referenced, ctx)
        for target in markup.extract_asset_embed_targets(content):
            key, candidates = markup.asset_candidates(target, ctx.asset_index)
            resolved = markup.resolve_asset_path(target, ctx.asset_index)
            if resolved is not None:
                # Record the ONE file this names, not every same-suffix
                # candidate: keeping siblings alive would mean the report could
                # never name a file no page can reach. Recorded rather than
                # skipped because this sweep reads the RAW text -- an embed in
                # frontmatter is split off before rendering, so the rendered
                # pass never saw it.
                referenced.add(resolved)
            elif candidates:
                # Ambiguous: D4 has the renderer refuse to choose, so it emits a
                # literal reaching none of them while a reader sees one. Every
                # candidate counts, or two files a page is using land on a
                # deletion list.
                referenced.update(candidates)
            elif key:
                referenced.update(self._assets_reachable_from(key, ctx.identity))
        for url in markup.extract_asset_urls(content):
            self._note_asset_reference(url, referenced, ctx)
        return referenced, rendered_ok

    def _note_asset_reference(self, url: str, referenced: set[str], ctx: _ScanContext) -> None:
        """Records whatever listed asset `url` reaches.

        An exact listed path needs no filesystem question, and asking one would
        be worse than redundant: `identity` is sampled once before the scan, so
        a file REPLACED by rename during it (git checkout, rsync, a sync
        daemon, Finder "Replace") gets a new inode and its reference silently
        stops counting -- while the reference itself existed throughout.
        """
        normalized = posixpath.normpath(url)
        if url in ctx.listed:
            referenced.add(url)
        elif normalized in ctx.listed:
            referenced.add(normalized)
        elif (by_nfc := ctx.listed_by_nfc.get(unicodedata.normalize("NFC", normalized))) is not None:
            # Extraction NFC-normalizes; `list_asset_paths()` returns the bytes
            # the filesystem gave it, deliberately (see `resolve_asset_path`).
            # A file saved NFD -- what macOS writes, and Korean filenames make
            # that ordinary here -- therefore never matches as a STRING, and
            # only a normalization-insensitive volume rescued it. ext4 is what
            # this app deploys onto, so on the deployment target the rescue is
            # not there and a displayed image lands on the deletion list.
            #
            # A LIST, every entry credited (round 46): two distinct on-disk
            # files can share one NFC-normalized form on a
            # composition-preserving filesystem, and picking only one -- as a
            # single-path dict used to -- risked calling the genuinely-
            # referenced twin an orphan. Same "every candidate counts" rule
            # `asset_candidates()` already applies to a same-basename tie.
            referenced.update(by_nfc)
        else:
            referenced.update(self._assets_reachable_from(url, ctx.identity))

    def list_history_paths(self) -> list[str]:  # noqa: C901 -- one branch per guard, same shape as _list_vault_paths
        """Every page path the `.srcs` mirror holds history for.

        The mirror image of `list_page_paths()`, and NOT shared with it the way
        `list_asset_paths()` is: that pair walks one tree and differs only in a
        filename predicate, while this walks a DIFFERENT tree under different
        rules. `.srcs` lives behind a dot segment that the page walk exists to
        exclude, so pointing that walk here would mean disabling the guard that
        keeps history out of the page list -- the exact confusion both lists
        are built to prevent.

        The guards that DO carry over are carried, because the reasons they
        exist do not change with the tree: an unlistable subdirectory must
        raise rather than silently shrink the answer (`_reraise_scandir_error`), a filename
        that is not valid UTF-8 must be dropped with a log line rather than
        crash JSON serialization later, a directory named `foo.md.srcs` is not
        a history file, and a symlink pointing out of the mirror is not part of
        it. See `_list_vault_paths()` for the full account of each.

        Returns page paths, not history paths -- `foo/bar.md`, not
        `foo/bar.md.srcs` -- so the answer can be compared with
        `list_page_paths()` directly. That comparison is the whole point, and
        it is also why an entry that does not name a page shape at all is
        dropped rather than returned: it could never appear on the other side,
        so it would be a permanent, meaningless difference.
        """
        self._check_root_is_usable()
        self._check_history_dir_is_usable()
        history_root = self.root / self.history_dirname
        try:
            if not stat.S_ISDIR(_mode(history_root)):
                return []
            history_resolved = history_root.resolve()
        except OSError as exc:
            logger.error("list_history_paths: OS error checking %s: %s", history_root, exc)
            raise StorageMisconfiguredError from exc

        found: list[Path] = []
        try:
            for dir_path, _dirnames, filenames in _walk_tree(history_root):
                found.extend(dir_path / name for name in filenames if name.endswith(_HISTORY_SUFFIX))
        except OSError as exc:
            failing = getattr(exc, "filename", None) or str(history_root)
            logger.error("list_history_paths: permission/OS error scanning %r: %s", failing, exc)
            raise StorageAccessError(str(failing)) from exc

        paths: list[str] = []
        for fs_path in found:
            rel = fs_path.relative_to(history_root).as_posix()[: -len(_HISTORY_SUFFIX)]
            if not rel:
                continue
            if not _is_page_filename(rel):
                # `junk.srcs` names no page: `_history_fs_path()` only ever
                # writes `<page>.md.srcs`, so anything else in this tree was
                # put there by something other than this storage. Dropping it
                # matters more than it looks -- returned, it becomes a path
                # `external_changes()` cannot read, which lands in `unscanned`
                # and turns `complete` false FOREVER on a wiki with nothing
                # wrong. A flag that is always on is a flag people learn to
                # ignore, which is section 9.6's own argument about banners.
                logger.warning("list_history_paths: %r is in the history tree but names no page", rel)
                continue
            try:
                rel.encode("utf-8")
            except UnicodeEncodeError:
                logger.warning("list_history_paths: skipping a history file whose name is not valid UTF-8")
                continue
            # Dot segments are excluded on the page side at every level, so a
            # history entry under one could never be compared against a page
            # that is allowed to exist. Keeping the rule identical is what lets
            # "in one list but not the other" mean something.
            if any(segment.startswith(".") for segment in rel.split("/")):
                continue
            try:
                if not stat.S_ISREG(_mode(fs_path)):
                    continue
                # Resolved UNCONDITIONALLY rather than only when the leaf is
                # itself a symlink, matching `_list_vault_paths()`. Measured,
                # because the obvious justification for this is wrong: an entry
                # cannot be reached THROUGH a symlinked directory, since
                # `os.walk()` does not descend into one, so today the leaf is
                # the only symlink that can appear here and the gated form would
                # have caught the same cases. What the unconditional form buys
                # is that the guard does not depend on that default staying
                # false -- adding `followlinks=True` to `_walk_tree()` would
                # otherwise silently reopen the escape it exists to close. One
                # `stat` per history entry is the price.
                if not fs_path.resolve().is_relative_to(history_resolved):
                    logger.warning("list_history_paths: skipping %r -- it resolves outside the history tree", rel)
                    continue
            except OSError as exc:
                # RAISED, not skipped -- `_list_vault_paths()` does the same on
                # its own per-entry `is_file()`. Skipping would drop a history
                # entry from the answer, and `external_changes()` reads a
                # missing entry as "that page was never orphaned": a page really
                # gone from the vault would go unreported while the report still
                # called itself complete. That is the shape section 9.6 exists
                # to rule out, reached through a permission bit.
                logger.error("list_history_paths: permission/OS error on %r: %s", rel, exc)
                raise StorageAccessError(rel) from exc
            paths.append(rel)
        return sorted(paths)

    def _live_page_is_there_after_all(self, rel_path: str) -> bool:
        """`external_changes()`'s re-check of one candidate. See its call site
        for why the answer from the unlocked tree walk is not good enough and
        why taking the page's own lock makes this one definitive."""
        with self._lock_for(rel_path):
            return self._safe_exists(self._page_fs_path(rel_path), rel_path)

    def external_changes(self) -> ExternalChangeReport:  # noqa: C901 -- three passes, each with its own guard
        """History whose live page is gone. See `WikiStorage.external_changes`.

        Three passes, and the order is forced:

        1. history minus live pages, which is the candidate set;
        2. drop the ones the wiki itself explains -- a `[deleted]` or
           `[moved to ...]` tombstone at HEAD is this storage saying what
           happened, not a mystery;
        3. only if anything survives, read the live pages and try to match.

        Pass 3 is guarded by pass 2 on purpose. It is an O(pages) content scan,
        and the steady state of a healthy wiki is that pass 2 empties the set --
        so the expensive half does not run at all on the overwhelmingly common
        tick. Same shape as `alias_index()`'s deferred build (SPEC section 8).

        Matching is byte-equality of the orphan's HEAD content against a live
        page's current content *as SimpleRCS would store it* (`_for_simple_rcs`,
        the same transform as `write_page()`'s no-op guard -- HEAD comes back
        from `checkout()` already LF-canonical and newline-terminated, and a
        `.md` file on disk is neither). That is deliberately strict about the
        one thing it is meant to be strict about: a rename plus an edit does not
        match, and is reported as a delete plus (silently) a new page. That is
        the safe direction -- claiming a rename that did not happen would tell
        someone to move a history onto a page that has its own. It is not strict
        about SimpleRCS's own EOL policy, which is not something the user did.

        Two further refusals, both because a wrong `"renamed"` is worse than an
        honest `"unclear"`:

        - **empty content never matches.** Empty pages are ordinary (Obsidian
          makes one every time someone opens a daily note) and they are all
          byte-identical, so content equality carries no information there.
        - **the candidate has to look new.** A live page whose history is
          longer than the single `(external edit)` commit that capture writes
          is a page with a life of its own; content equal to some orphan is a
          coincidence, not evidence that the orphan is its past.
        """
        history_paths = self.list_history_paths()
        live_paths = self.list_page_paths()
        live_by_nfc = {unicodedata.normalize("NFC", p): p for p in live_paths}

        candidates: list[str] = [p for p in history_paths if unicodedata.normalize("NFC", p) not in live_by_nfc]

        orphans: list[tuple[str, HistoryEntry]] = []
        unscanned: list[str] = []
        scanned = 0
        for rel_path in candidates:
            scanned += 1
            try:
                newest = self.get_history(rel_path, limit=1)
            except WikiStorageError as exc:
                # Into the report, not only into the log. A history this call
                # cannot read produces no entry, and an empty answer reads as
                # "nothing happened" -- which is the one thing this report must
                # never say wrongly. The page it belonged to may well be gone.
                logger.warning("external_changes: could not read history for %r: %s", rel_path, exc)
                unscanned.append(rel_path)
                continue
            if not newest:
                # A history file that yields no commits. MEASURED: this is what
                # a corrupted `.srcs` looks like from here -- `get_history()`
                # returns `[]` rather than raising, so the `except` above never
                # fires for it. An empty-but-valid history (a write that died
                # between creating the file and committing) is indistinguishable
                # from that, and both mean the same thing to this report: there
                # is a history here whose contents cannot be read, next to a
                # page that is gone. Saying nothing would let real corruption
                # read as "nothing happened", which is the one answer this
                # report must never give wrongly.
                logger.warning("external_changes: history for %r yields no commits", rel_path)
                unscanned.append(rel_path)
                continue
            message = newest[0].message or ""
            # The wiki's own machine-recognizable markers (see `_CAPTURE_LOG`'s
            # comment on the convention). A page that left through the front
            # door is not an external change.
            if _is_tombstone_log(message):
                continue
            # The live page's absence, re-checked HERE -- under that page's
            # own lock, and only for a candidate that has already survived
            # every cheaper filter. Round 52.
            #
            # `candidates` came out of two independent, UNLOCKED tree walks
            # (`list_history_paths()` then `list_page_paths()`), and
            # `write_page()` creates a page's `.srcs` -- SimpleRCS's
            # constructor writes a real header-only file the moment it opens
            # a not-yet-existing path -- BEFORE it commits, while the live
            # `.md` only appears at the very end, when `_atomic_write()`
            # renames it in. So every create has a window in which the
            # history exists and the page does not, and a create whose window
            # straddled the two walks landed in `candidates`: pass 2 drops
            # only tombstones and an ordinary FIRST commit is not one, so the
            # page became an "orphan" and pass 3 matched its HEAD against a
            # live-page snapshot that by construction did not contain it. The
            # report then said `verdict: "deleted"`, `reason: "no live page
            # holds this content"`, `complete: true` -- about a page this
            # wiki had just created and that answers `GET` at that exact path.
            # The docstring's own thesis is that a report like this must never
            # say "nothing happened" wrongly; saying "deleted" wrongly is the
            # same defect pointing the other way, and it is the one this
            # report exists to be believed about.
            #
            # Taking `_lock_for(rel_path)` is what makes the answer definitive
            # rather than one more unlocked sample: `write_page()` holds that
            # same lock (through `_locked_for_write()`) from before it opens
            # SimpleRCS until after the rename, so by the time this acquires
            # it the create has either not started -- in which case its
            # history was not in `history_paths` either -- or has finished,
            # live file and all.
            if self._live_page_is_there_after_all(rel_path):
                continue
            orphans.append((rel_path, newest[0]))

        if not orphans:
            return ExternalChangeReport(changes=[], scanned=scanned, unscanned=unscanned, complete=not unscanned)

        # Keyed on a DIGEST, not on the content itself. The comparison is byte
        # equality either way, but a dict of every page's full text is resident
        # for the whole call, and `_MAX_AGGREGATE_SCAN_BYTES` puts that at up to
        # 500MB on a big vault -- for an answer that is a handful of paths.
        # `orphaned_assets()` keeps only references for the same reason.
        by_digest: dict[str, list[str]] = {}
        total_bytes_read = 0
        for rel_path in live_paths:
            with self._lock_for(rel_path):
                if not self._safe_exists(self._page_fs_path(rel_path), rel_path):
                    unscanned.append(rel_path)
                    continue
                content, total_bytes_read, _dropped = self._read_page_content_within_aggregate_budget(
                    rel_path, total_bytes_read
                )
            if content is None:
                unscanned.append(rel_path)
                continue
            # Through `_for_simple_rcs()`, like every other comparison in this
            # module that puts a live file next to stored history (`write_page`'s
            # no-op guard, `_capture_out_of_band_content`'s drift test). The
            # other side of this comparison is `checkout()` output, so it always
            # carries SimpleRCS's own commit-time trailing newline; a `.md` file
            # on disk need not. Digesting the live text RAW made a page whose
            # file has no trailing newline -- the ordinary shape for a note
            # Obsidian saved, and out-of-band files are first class here -- fail
            # to match its own history after a rename, so the report said
            # `deleted` for a page sitting right there under a new name. That is
            # SimpleRCS's EOL policy, not an edit the user made, and the
            # strictness this report wants is about edits. (The `_without_cr`
            # half is belt and braces here: `read_text()` already folds `\r\n`
            # on the way in. It is applied anyway so that this side and the
            # commit side stay ONE transform rather than two that agree today.)
            by_digest.setdefault(_content_digest(_for_simple_rcs(content)), []).append(rel_path)

        changes: list[ExternalChange] = []
        for rel_path, head in orphans:
            verdict, moved_to, reason = self._external_change_verdict(rel_path, head, by_digest)
            changes.append(
                ExternalChange(
                    path=rel_path,
                    version=head.version,
                    author=head.author,
                    date=head.date,
                    verdict=verdict,
                    moved_to=moved_to,
                    reason=reason,
                )
            )
        return ExternalChangeReport(
            changes=changes,
            scanned=scanned,
            unscanned=unscanned,
            complete=not unscanned,
        )

    def _external_change_verdict(
        self, rel_path: str, head: HistoryEntry, by_digest: dict[str, list[str]]
    ) -> tuple[ExternalChangeVerdict, str | None, str]:
        """One orphan's verdict. Split out so each refusal is a named branch."""
        try:
            past = self.get_version(rel_path, head.version)
        except WikiStorageError as exc:
            return "unclear", None, f"its last version could not be read ({exc})"

        if not past.content.strip():
            return (
                "unclear",
                None,
                "its last version was empty, and empty pages are all identical -- content cannot identify a rename",
            )

        matches = by_digest.get(_content_digest(_for_simple_rcs(past.content)), [])
        if not matches:
            return "deleted", None, "no live page holds this content"
        if len(matches) > 1:
            return "unclear", None, "more than one live page holds this content: " + ", ".join(sorted(matches))

        target = matches[0]
        looks_new = self._looks_freshly_captured(target)
        if looks_new is None:
            return "unclear", None, f"{target} holds this content but its own history could not be read"
        if not looks_new:
            return (
                "unclear",
                None,
                f"{target} holds this content but has a history of its own, so this is a coincidence rather than "
                "evidence of a rename",
            )
        return "renamed", target, f"{target} holds byte-identical content and has only a capture commit"

    def _looks_freshly_captured(self, rel_path: str) -> bool | None:
        """Whether `rel_path` looks newly arrived -- `None` when that cannot be told.

        The evidence a rename leaves at the DESTINATION: either reconcile has
        not run since the file appeared (no history at all), or it has run once
        and written the single `(external edit)` version it writes for a file
        history has never seen. Anything longer is a page that was already
        living there.

        Three-valued rather than boolean, and the third value is the point. A
        history this cannot read is not evidence that the page has one -- but
        collapsing that into `False` made the caller say "it has a history of
        its own", asserting the very thing that could not be checked. The
        verdict is `unclear` either way; only the sentence explaining it
        differs, and that sentence is what a person acts on.
        """
        try:
            history = self.get_history(rel_path, limit=2)
        except WikiStorageError as exc:
            logger.warning("external_changes: could not read history for candidate %r: %s", rel_path, exc)
            return None
        if not history:
            return True
        return len(history) == 1 and history[0].author == _CAPTURE_AUTHOR

    def orphaned_assets(self) -> OrphanReport:
        """Attachments no page embeds. See `OrphanReport` for why its shape is defensive.

        This answer gets read as "files you can delete", so every way it could
        name a file that is actually in use is closed explicitly -- and the two
        that could not be closed are stated on `OrphanReport` rather than left
        to be discovered. The list grew once already: verifying the finished
        feature end to end turned up three more paths than the design
        anticipated (ordinary CommonMark images, symlink aliases and case-only
        differences that the serving route resolves but the index does not, and
        embeds inside footnote definitions, which `extract_wikilinks()` used to
        mask wholesale -- it now scans them, round 47, so this path is covered
        twice rather than once).
        Treat any new syntax the renderer learns as a new path into this list.

        An AMBIGUOUS embed counts as referencing EVERY candidate, via
        `markup.asset_candidates()` rather than `resolve_asset_path()`. The
        renderer refuses to choose between two same-named attachments (SPEC
        section 4.10 D4) and that refusal must not read as "neither is used" --
        it would put both `a/dup.png` and `b/dup.png` on a deletion list while
        a page renders one of them.

        A page whose content could not be read lands in `unscanned` and clears
        `complete`. Its embeds were never seen, so anything only it references
        would look unreferenced. The alternative -- returning a shorter list
        with no signal -- is the failure mode this whole section of the SPEC
        exists to avoid, just relocated to the one report where being wrong
        costs a file.

        Shares `_read_page_content_within_aggregate_budget()` with
        `get_backlinks()`/`get_link_graph()`, so the 500MB aggregate cap is
        enforced once rather than reimplemented a third time. Per-page locks
        for the duration of each read, never one lock for the sweep -- the
        same trade `reconcile()` documents.

        Local-only, like `list_asset_paths()` it builds on and for the same
        reason: a backend with no filesystem underneath has no attachments to
        have opinions about.
        """
        asset_paths = self.list_asset_paths()
        # Keyed by NFC so an extracted URL (always NFC) can meet a path the
        # filesystem handed back in whatever composition it stores -- see
        # `_note_asset_reference`. A LIST of paths per key, not one path
        # (round 46): two distinct on-disk files can share one
        # NFC-normalized form on a composition-preserving filesystem (ext4,
        # this app's deployment target), and a single-path dict silently
        # kept whichever one happened to iterate last.
        listed_by_nfc: dict[str, list[str]] = {}
        for asset_path in asset_paths:
            listed_by_nfc.setdefault(unicodedata.normalize("NFC", asset_path), []).append(asset_path)
        # Derived from `listed_by_nfc`, not a second independent pass over
        # `asset_paths` (round 46): every listed path lands in exactly one
        # group above, so re-walking `asset_paths` a second time to build an
        # equivalent set duplicated the O(n) work and, worse, kept the two in
        # sync only because both loops happened to iterate the identical
        # list -- a future change to either would have desynced them with
        # nothing to catch it.
        listed_assets = {p for group in listed_by_nfc.values() for p in group}
        asset_index = markup.build_target_index(asset_paths)
        asset_by_identity = self._asset_identity_map(asset_paths)
        # Built once for the whole scan. Letting each page's render rebuild them
        # made this O(P^2) -- see `render.build_markdown`'s `prebuilt_indexes`.
        # ONE listing for the whole report. Two calls meant two full tree
        # walks and, worse, two different snapshots: a page renamed between
        # them appeared in one and not the other, so which behaviour you got
        # depended on which call happened to run first.
        page_paths = self.list_page_paths()
        page_index = markup.build_target_index(page_paths)
        # A THUNK, memoized by `alias_index()` itself, so the wiki-wide
        # frontmatter scan behind it happens at most once per report and only
        # if some link actually fails to resolve by filename.
        alias_index = self.alias_index()
        embed_budget = [_MAX_ORPHAN_EMBED_BYTES]
        # Built ONCE, not per page: the closure only ever reads `embed_budget`
        # by reference, so a fresh one every iteration bought nothing but an
        # extra allocation per page.
        scan_ctx = _ScanContext(
            known_paths=page_paths,
            embed_source=self._embed_source_for_scan(embed_budget),
            alias_index=alias_index,
            page_index=page_index,
            asset_index=asset_index,
            identity=asset_by_identity,
            listed=listed_assets,
            listed_by_nfc=listed_by_nfc,
        )
        referenced: set[str] = set()
        unscanned: list[str] = []
        scanned = 0
        total_bytes_read = 0
        budget_dropped = 0

        for rel_path in page_paths:
            with self._lock_for(rel_path):
                if not self._safe_exists(self._page_fs_path(rel_path), rel_path):
                    # Gone between the snapshot and now. Recorded as unscanned
                    # rather than skipped, because this cannot tell a DELETE
                    # from a RENAME: a deleted page really cannot be hiding a
                    # reference, but a renamed one still holds every reference
                    # it had -- under a name the snapshot does not contain, so
                    # it is never scanned under either. Silently continuing
                    # would report those references' attachments as unused with
                    # `complete: true`.
                    unscanned.append(rel_path)
                    continue
                content, total_bytes_read, was_budget_drop = self._read_page_content_within_aggregate_budget(
                    rel_path, total_bytes_read
                )
            if content is None:
                unscanned.append(rel_path)
                if was_budget_drop:
                    budget_dropped += 1
                continue
            scanned += 1
            page_references, rendered_ok = self._asset_references_in(content, rel_path, scan_ctx)
            referenced |= page_references
            if not rendered_ok:
                unscanned.append(rel_path)
            # Ordinary markdown `![alt](/assets/…)` counts too. Found by testing
            # the finished feature end to end: `extract_wikilinks()` sees only
            # `![[…]]`, so an image written in plain CommonMark -- which mistune
            # renders and `/assets/*` serves, i.e. one the reader is looking at
            # right now -- was reported as safe to delete. Matched by PATH, not
            # through the suffix index: a URL already names a location, and
            # widening it to basenames here would let `[link](notes/x.png)` keep
            # an unrelated `other/x.png` alive.

        if budget_dropped:
            logger.error(
                "orphaned_assets: aggregate content-scan budget (%d bytes) exceeded -- %d page(s) "
                "unscanned, so the orphan list is INCOMPLETE and must not be treated as safe to delete",
                _MAX_AGGREGATE_SCAN_BYTES,
                budget_dropped,
            )

        # Only files this wiki can actually SHOW are candidates for deletion.
        # A `.canvas`, a `.txt`, a `.zip` is not an attachment this app has any
        # opinion about: `/assets/*` refuses to serve it and no embed can
        # render it, so putting it on a list a person reads as "safe to delete"
        # is a category error -- and a costly one, since an Obsidian Canvas is
        # a document its owner is actively using. They stay in the reference
        # scan (a name inside one can still keep an image alive is a separate,
        # documented limit) but never in the answer.
        #
        # `.xlsx`/`.docx` moved the OTHER way on 2026-08-26, and it is worth
        # saying out loud because it is the one consequence of that change
        # that touches a list a person may act on: they joined
        # EMBEDDABLE_EXTENSIONS, so an Office attachment no page references is
        # now reported here where it previously was not. That is the correct
        # answer under this comment's own rule -- the app can show one, so it
        # is an attachment this wiki has an opinion about -- and it is why
        # this line reads the constant instead of restating the list. The
        # report stays ADVISORY either way (see `orphan_assets`' own
        # docstring): it names files for which no reference was FOUND, not
        # files proven unused, and attachments have no history to recover from
        # (D10).
        deletable = [p for p in asset_paths if p.lower().endswith(markup.EMBEDDABLE_EXTENSIONS)]
        return OrphanReport(
            orphans=sorted(set(deletable) - referenced),
            assets=len(deletable),
            scanned=scanned,
            unscanned=sorted(unscanned),
            complete=not unscanned,
        )

    def _list_vault_paths(  # noqa: C901 -- round-37 non-UTF-8-filename guard added a branch
        self,
        *,
        matches: Callable[[str], bool],
        caller: str,
        check_history: bool,
    ) -> list[str]:
        """Shared traversal behind `list_page_paths()` and `list_asset_paths()`.

        Every guard below was added by a separate audit round against a
        separate real failure -- a non-UTF-8 filename taking down every HTML
        page in the wiki, an unlistable subdirectory silently shrinking the
        result, a root-escaping symlink republishing outside content through
        `/graph`. They are shared rather than copied because a second copy of
        this list is how the two answers drift apart silently, which is the
        same reasoning that put `IMAGE_EXTENSIONS` in one module (SPEC
        section 4.8). `matches` is the ONLY thing that differs between the
        two callers.
        """
        self._check_root_is_usable()
        if check_history:
            # Found auditing this in round 36: `_check_history_dir_is_usable()`'s
            # own docstring already CLAIMED this call existed here ("Called
            # from the same two entry points (_normalize_rel_path()/
            # list_page_paths()) as _check_root_is_usable(), immediately after
            # it") -- but it was never actually wired in, so that claim was
            # simply false. Every single-page operation (`_normalize_rel_path()`,
            # used by read_page/write_page/delete_page/get_history/get_version/
            # diff_versions) already calls both checks -- without this,
            # `list_page_paths()` (and everything built on it: `list_pages()`,
            # `get_recent_changes()`, `get_backlinks()`, `get_link_graph()`)
            # was the one path that only checked `root`, never `history_dirname`.
            # A dangling/misconfigured `.srcs` tree made `GET /pages`, the HTML
            # sidebar/list view, `GET /recent-changes`, backlinks, and the
            # graph view all silently return a normal 200 with every page's
            # version/author/date/message blank -- instead of the clear
            # `StorageMisconfiguredError` (500) a direct single-page GET on the
            # exact same broken storage already correctly raises -- exactly
            # the misleading-empty-data failure mode `_check_history_dir_is_usable()`
            # exists to prevent in the first place, just never actually applied
            # to the ONE surface (whole-wiki listings) an operator is most
            # likely to be watching when trying to notice something's wrong.
            self._check_history_dir_is_usable()
        # This `self.root.exists()` is a second, separate call from the one
        # inside `_check_root_is_usable()` just above -- that one raising
        # `StorageMisconfiguredError` on an OSError means this one is
        # already safe for the overwhelmingly common case, but not
        # airtight: the two calls aren't atomic, so a permission change
        # landing in the microseconds between them (or a symlink loop that
        # only manifests non-deterministically) could still let this one
        # raise an uncaught OSError, crashing the request with a raw 500
        # instead of the graceful StorageMisconfiguredError JSON/HTML error
        # response every other root-level failure gets (found auditing
        # this in round 11 as the second of two culprits alongside
        # `_check_root_is_usable()` itself, which was already fixed
        # separately). Narrow as the window is, wrapping it costs nothing
        # and keeps this method's failure mode consistent with every other
        # entry point on this class.
        try:
            root_exists = _mode(self.root) != 0
        except OSError as exc:
            logger.error("WIKI_ROOT (%s): permission/OS error while checking it: %s", self.root, exc)
            raise StorageMisconfiguredError from exc
        if not root_exists:
            return []
        paths = []
        # Resolved once, up front, and reused by every entry's own
        # symlink-escape check below -- see that check's own comment.
        root_resolved = self.root.resolve()

        # Sorting Path objects (the old `sorted(self.root.rglob(...))`) is
        # NOT equivalent to sorting the relative-path *strings* this method
        # actually returns: PurePath comparison orders by path-segment
        # tuples, not by the joined string, so e.g. a file "foo.md" and a
        # directory "foo/bar.md" come out in the opposite order ("foo/bar.md"
        # before "foo.md") from a plain string sort ("foo.md" before
        # "foo/bar.md", since "." sorts before "/" in ASCII) -- found
        # auditing this: build the rel_path strings first, sort those.
        #
        # `_walk_tree(self.root)`, not the old `self.root.rglob(
        # "*.md")` -- found auditing this in round 40. `rglob()`'s own
        # underlying directory walk SILENTLY swallows any OSError/
        # PermissionError encountered while `os.scandir()`-ing a
        # directory during the recursive descent -- it just treats that
        # directory as if it had no entries at all, with no warning, no
        # exception, nothing for round 18's own per-entry `is_file()`
        # guard just below to ever even see (that guard only runs for
        # paths `rglob()` actually YIELDS -- an unreadable directory's
        # contents are never yielded in the first place). Round 39's
        # `check_usable()` (called eagerly at startup) doesn't catch this
        # either: `Path.exists()`/`Path.is_dir()` on a SPECIFIC, named
        # path only ever need EXECUTE (traverse) permission on that
        # path's OWN PARENT, never READ permission on the path itself --
        # which is what `os.scandir()`/listing a directory's CONTENTS
        # actually requires. So a directory that's stat-able (exists, is
        # a directory) but not LISTABLE -- e.g. `chmod 111` on WIKI_ROOT
        # itself (execute-only, a real "traversable but not browsable"
        # Unix permission shape), or -- far more commonly -- just one
        # ordinary subdirectory somewhere under an otherwise-fine root
        # losing read permission (an admin `chmod 000` on one folder, a
        # partially-restored backup, a Dropbox/JuiceFS sync leaving one
        # folder's ACLs wrong -- this module's own docstring repeatedly
        # calls exactly this class of "admin-locked-down subtree" a
        # first-class, expected scenario) -- passed `check_usable()`
        # cleanly (no error at startup, `/health` reports 200), yet this
        # method silently returned FEWER paths than actually exist, with
        # ZERO indication anything was wrong: not merely cosmetic, since
        # a page under the inaccessible subtree stays fully readable/
        # writable BY DIRECT PATH the whole time (`_normalize_rel_path()`
        # only needs the SAME execute-only permission on ancestors that a
        # known name always has) -- so the observable symptom was a page
        # invisible from `GET /pages`, the sidebar rendered on every HTML
        # page, `GET /recent-changes`, `get_backlinks()` (any link
        # pointing AT it renders as an unresolved/dashed node instead of
        # resolving), and `get_link_graph()`, while being perfectly
        # readable/writable if you already knew its exact path -- exactly
        # the "wiki looks empty/incomplete rather than misconfigured"
        # failure class `check_usable()`'s own docstring says round 39
        # was added specifically to eliminate, just reached through a
        # permission combination `exists()`/`is_dir()` alone can never
        # detect. `_reraise_scandir_error` (module level, shared with
        # `list_history_paths()`) re-raises the SAME `OSError`
        # `os.scandir()` itself raised, unchanged, letting the `except
        # OSError` block below map it to `StorageAccessError` the same way
        # every OTHER permission failure on this class already is -- not a
        # new error shape, just finally catching one that used to vanish
        # silently. With ONE exception, added in round 50: a directory that
        # is simply GONE by the time the walk reaches it (ENOENT/ENOTDIR)
        # is skipped rather than re-raised, because `rglob()` skipped it too
        # and was right to -- see that function's own docstring for the
        # measurement and for why `StorageAccessError` is the wrong answer
        # to a page directory this very class just `rmdir()`'d.
        found_paths: list[tuple[Path, str]] = []
        try:
            for dir_path, dirnames, filenames in _walk_tree(self.root):
                # Pruned in place, so the walk never descends into a
                # directory whose entries this method discards anyway --
                # found auditing this in round 47, widened to the whole
                # discard rule in round 48. The two `continue`s further
                # down (`if self.history_dirname in segments` / `if any(
                # segment.startswith("."))`) already threw away every path
                # under either kind at any depth, so the descent only ever
                # cost work -- but it also meant `onerror` re-raised any
                # scandir failure INSIDE one and failed the whole listing.
                # A directory that is writable and traversable but not
                # readable (0300 -- a mode `_check_dir_is_usable()`
                # accepts, so `/health` is 200 and every single-page
                # read/write keeps working) took out GET /pages, the
                # sidebar on every HTML page, /recent-changes, /graph,
                # backlinks and /check-links with a 500 naming a path the
                # listing never wanted. It also falsified
                # `list_asset_paths()`'s own documented promise that a
                # broken history tree cannot stop the attachment listing.
                # Round 47 removed exactly one name at exactly one level
                # (`<root>/.srcs`), which left the identical failure in
                # place for `<root>/.obsidian` -- present in EVERY Obsidian
                # vault, which is this project's whole premise -- for
                # `<root>/.git`, and for a nested `<root>/notes/.srcs`; the
                # real vault at `wiki_data/` has all three names side by
                # side at its root. The prune is the walk-side spelling of
                # the discard rule, so it has to be the SAME rule.
                # `list_history_paths()` walks the history tree
                # deliberately and still reports its failures.
                dirnames[:] = [name for name in dirnames if name != self.history_dirname and not name.startswith(".")]
                folder = "" if dir_path == self.root else f"{dir_path.relative_to(self.root).as_posix()}/"
                found_paths.extend((dir_path / name, folder + name) for name in filenames if matches(name))
        except OSError as exc:
            failing_path = getattr(exc, "filename", None) or str(self.root)
            logger.error("%s: permission/OS error scanning the wiki tree at %r: %s", caller, failing_path, exc)
            raise StorageAccessError(str(failing_path)) from exc

        for fs_path, rel_path in found_paths:
            try:
                rel_path.encode("utf-8")
            except UnicodeEncodeError:
                # Found auditing this in round 37. On a POSIX filesystem
                # that permits arbitrary bytes in filenames (ext4/xfs --
                # the realistic Linux deployment target for this app,
                # unlike the macOS/APFS dev machine, which refuses to
                # even CREATE such a name), Python decodes a filename
                # that isn't valid UTF-8 via the platform's
                # `surrogateescape` error handler into a `str` containing
                # LONE SURROGATE codepoints (e.g. byte 0xFF becomes
                # U+DCFF) -- this succeeds completely silently, no
                # exception anywhere during `rglob()`/`.is_file()`. That
                # surrogate-laden string used to flow straight through
                # into this method's return value, then into
                # `list_pages()` -> `PageSummary`/`PageInfo.path`, where
                # it crashed FastAPI's JSON response serialization
                # (`UnicodeEncodeError: 'utf-8' codec can't encode
                # characters ...: surrogates not allowed`) with NO
                # registered exception handler for it -- an unmapped,
                # non-JSON 500 (the same class of gap round 9's
                # ResponseValidationError handler was added to close for
                # a different trigger). Worse than a single endpoint:
                # the shared sidebar -- rendered on literally every
                # HTML page -- also iterates this method's output and
                # embeds each path into the returned HTML string, which
                # crashes `HTMLResponse`'s own UTF-8 encoding the same
                # way -- so ONE badly-encoded filename anywhere under
                # WIKI_ROOT used to take down every HTML page in the
                # wiki, not just `GET /pages`. A realistic, non-malicious
                # trigger this module's own docstring already treats as
                # first-class ("placed directly under WIKI_ROOT...
                # synced via Dropbox/JuiceFS", "friendly to being opened
                # directly in an editor"): a tar/rsync restore from a
                # different locale, a Samba share preserving raw
                # Windows-1252/EUC-KR bytes (this deployment has real
                # Korean content, per the futureworklab.co.kr domain), or
                # an editor bug -- distinct from, and never covered by,
                # the existing non-UTF-8-*content* handling
                # (`PageEncodingError`), which only guards a page's
                # BYTES, never its filename. Cannot be triggered directly
                # through the HTTP API itself (Starlette's own URL
                # percent-decoding replaces invalid byte sequences with
                # U+FFFD, not surrogates) -- this requires a pre-existing
                # badly-encoded filename already on disk, matching this
                # module's own stated support for exactly that class of
                # external sync/restore. Skipped here, at the source (the
                # same "fixes every caller at once" reasoning as the
                # dot-prefix/directory-collision/symlink-escape filters
                # just below), with a warning logged so an operator can
                # actually find and fix it -- rather than every listing-
                # based route in the app crashing until they do.
                logger.warning(
                    "%s: skipping %r -- filename is not valid UTF-8 (likely "
                    "surrogateescape-decoded from a non-UTF-8 byte sequence on disk, e.g. from an "
                    "external sync/restore) -- this page is invisible via the API until its filename "
                    "is fixed on disk",
                    caller,
                    rel_path,
                )
                continue
            segments = rel_path.split("/")
            if self.history_dirname in segments:
                continue  # defensive; history lives under a name .md pages can't use anyway
            if any(segment.startswith(".") for segment in segments):
                # Path.rglob(), unlike shell globbing, DOES match dotfiles
                # under a bare "*" pattern (verified directly) -- so a
                # hidden/dot-prefixed .md file dropped straight under
                # WIKI_ROOT (a common POSIX convention for "private"/
                # "draft", and this module's own docstring explicitly
                # supports pages placed directly on disk outside the API,
                # e.g. synced via Dropbox/JuiceFS) used to sail through
                # here and get listed everywhere (GET /pages, the sidebar
                # rendered on every single HTML page, tag/backlink/graph
                # views) while _normalize_rel_path() unconditionally
                # rejects any dot-prefixed segment with a 400
                # InvalidPagePathError (see its own comment: reserved for
                # {history_dirname}/) -- every single-page operation
                # (read/write/delete/history/version/diff) goes through
                # that check, so such a page was permanently visible
                # everywhere yet a dead link everywhere else (found
                # auditing this in round 12; routers/views.py's tag_view()
                # already had a defensive except InvalidPagePathError
                # specifically guarding against exactly this class of
                # list_page_paths()/_normalize_rel_path() contract
                # mismatch, with a comment admitting it didn't know a
                # concrete trigger -- this is that trigger). Filtering it
                # out here, at the source, fixes every caller at once
                # instead of requiring the same defensive catch at each of
                # list_pages()/the sidebar/get_backlinks()/
                # get_link_graph()/tag_view()/get_recent_changes().
                continue
            try:
                mode = _mode(fs_path, follow_symlinks=False)
                is_link = stat.S_ISLNK(mode)
                is_real_file = stat.S_ISREG(_mode(fs_path) if is_link else mode)
            except OSError as exc:
                # Every OTHER `.is_file()`/`.exists()` call in this class
                # is guarded against OSError (_safe_exists() itself, this
                # same method's own `self.root.exists()` a few lines above
                # -- see that fix's own round-11 comment, "narrow ... but
                # wrapping it costs nothing" -- and _head_meta()'s
                # history_path.is_file()) -- this per-entry check, added
                # in round 13 alongside the directory-collision filter
                # below, was the one remaining unguarded copy (found
                # auditing this in round 18). `_mode()` only swallows
                # OSErrors shaped like "doesn't exist" and re-raises
                # everything else, including PermissionError from a
                # containing directory whose access changes in the narrow
                # window between rglob() yielding this path and this
                # line's stat call -- the same class of TOCTOU race this
                # module's own docstring already treats as real (a
                # Dropbox/JuiceFS-synced or admin-locked-down subtree).
                # Left unguarded, this crashed the WHOLE wiki's listing
                # (GET /pages, the sidebar rendered on every page, tag/
                # backlink/graph views, recent-changes -- everything that
                # calls list_page_paths()) over one page's transient
                # permission blip, with an unmapped raw 500.
                logger.error("%s: permission/OS error checking %r: %s", caller, rel_path, exc)
                raise StorageAccessError(rel_path) from exc
            if not is_real_file:
                # What `is_file()` rejects here today: a DANGLING `*.md`
                # symlink and a non-regular file (FIFO, device) with a
                # page/asset name -- `os.walk()` puts both in `filenames`,
                # and each would be listed as a real page while every
                # single-page operation on it failed.
                #
                # A real DIRECTORY named "foo.md" -- the trigger this comment
                # named until round 47, and a normal side effect of writing a
                # *nested* page at "foo.md/bar.md" first
                # (page_path.parent.mkdir(parents=True) creates it) -- is why
                # the filter was added in round 13, back when this method
                # used `rglob("*.md")`, which matches directories too. Round
                # 40's switch to a walk collects candidates from
                # `filenames` only -- `dirnames` is touched solely to prune
                # the history tree -- so that case can no longer reach here
                # at all; it is history, not the live trigger. Before this
                # filter, such a phantom directory
                # got listed as if it were a real page everywhere
                # (GET /pages, the sidebar, tag/backlink/graph views), and
                # every single-page operation on it (read_page/write_page's
                # seed-read/delete_page's seed-read all call
                # page_path.read_text() unconditionally once _safe_exists
                # -- now is_file()-based, see its own docstring -- reports
                # True) would otherwise crash with an unhandled
                # IsADirectoryError, the same "listed everywhere, dead
                # link/hard crash everywhere else" shape round 12 already
                # fixed for dot-prefixed segments above (found auditing
                # this in round 13). Skipping it here, at the source, fixes
                # every caller at once, the same reasoning as that fix.
                continue
            if not is_link:
                # Its own real path, since the walk enters no symlinked folder. Every
                # screen lists the pages, and `resolve()` was most of the time that took.
                paths.append(rel_path)
                continue
            resolved_fs_path = fs_path.resolve()
            if not resolved_fs_path.is_relative_to(root_resolved):
                # A symlink under WIKI_ROOT whose target resolves OUTSIDE
                # root -- an ordinary artifact of many sync tools, shared-
                # notes setups, or an admin linking in a shared doc; this
                # module's own docstring already frames files "placed
                # directly under WIKI_ROOT... synced via Dropbox/JuiceFS"
                # as a normal, first-class scenario, and a symlink is a
                # completely ordinary way such a file lands in the tree.
                # `_normalize_rel_path()` (used by every single-page
                # operation -- read/write/delete/history/version/diff)
                # already resolves the candidate path and rejects exactly
                # this case with "path escapes the wiki root" -- but this
                # method never applied the identical check to what IT
                # lists, so such a path used to sail through here and get
                # listed as a normal page (GET /pages, the sidebar) while
                # every single-page operation on it correctly 400s.
                # Worse than the "listed but a dead link" shape rounds 12/
                # 13 already fixed for dot-prefixed segments/directory
                # collisions: get_backlinks()/get_link_graph() iterate
                # this method's own output and read each entry's content
                # via `_page_fs_path(other).read_text(...)` directly, with
                # no escape check of their own -- so a root-escaping
                # symlink's content (potentially real secrets from
                # anywhere the process can read) got silently scanned for
                # #tags/[[wikilinks]] and republished through the public
                # /pages/{path}/backlinks and /graph endpoints, even
                # though reading that same path directly is correctly
                # refused with a 400 (found auditing this in round 14).
                # Filtering it out here, at the source -- the same
                # "fixes every caller at once" reasoning as the two
                # filters just above -- closes this off for every
                # existing and future caller of list_page_paths(), not
                # just the two known-vulnerable ones.
                continue
            if resolved_fs_path.relative_to(root_resolved).as_posix() != rel_path:
                # An ordinary, non-escaping INTERNAL symlink -- both this
                # entry's own path and its real target are inside root
                # (the escape check just above already ruled out the
                # other case) -- e.g. `root/mirror.md ->
                # root/notes/foo.md`. `_normalize_rel_path()`'s own
                # companion fix (see that method's docstring) now
                # canonicalizes any single-page operation on either name
                # to the SAME resolved identity -- so listing `mirror.md`
                # here as if it were a second, independent page would
                # just be a literal duplicate entry pointing at content
                # every caller already sees once, under its real name
                # (found auditing this in round 21, alongside that
                # method's own critical fix: before it, the two names
                # didn't even resolve to the same lock/history/live-file
                # identity, so this was two ACTUALLY-independent-looking
                # pages, not merely a cosmetic duplicate). The real
                # target -- `notes/foo.md` here -- is still listed
                # normally on its own iteration of this same loop (it's
                # a regular file, not a symlink, so it hits neither this
                # branch nor the one above).
                continue
            paths.append(rel_path)
        return sorted(paths)

    def list_pages(self) -> list[PageInfo]:
        pages = []
        for rel_path in self.list_page_paths():
            with self._lock_for(rel_path):
                # Re-checked under THIS path's own lock, not trusted from
                # the list_page_paths() snapshot above (taken with no lock
                # held at all) -- delete_page() is a soft delete: it
                # commits a real "[deleted]" tombstone to the .srcs
                # history (a bumped version, the deleting user as author)
                # and only afterward unlinks the live .md file, all under
                # its OWN single lock acquisition for this same rel_path.
                # If that whole delete_page() call runs to completion in
                # the window between this method's snapshot and its own
                # (separate) lock acquisition for the same path, the
                # `_head_meta()` call below would happily return the
                # tombstone's real-looking metadata for a page whose live
                # file is already gone -- silently listing a "ghost" entry
                # (GET /pages, GET /recent-changes, and their HTML views)
                # that's inconsistent with page_exists()/read_page() for
                # the identical path at the identical moment, which both
                # correctly report "not found" (found auditing this in
                # round 20). get_recent_changes() is built directly on
                # this method, so it inherits the fix for free.
                if not self._safe_exists(self._page_fs_path(rel_path), rel_path):
                    continue
                meta = self._head_meta(self._history_fs_path(rel_path))
            pages.append(
                PageInfo(
                    path=rel_path,
                    # `meta.get(key) or default`, not `meta.get(key, default)`
                    # -- see read_page/write_page/get_history/get_version's
                    # own comments on why (SimpleRCS's HEAD-detection
                    # corruption bug can return a metadata dict with these
                    # keys *present but explicitly None*, which `.get(key,
                    # default)` only falls back for on a *missing* key).
                    # Found auditing this in round 7: this method -- and
                    # get_recent_changes(), which calls it -- was the one
                    # sibling missed when that fix was applied everywhere
                    # else, so a single corrupted page's None fields used
                    # to fail PageSummary's non-Optional str validation and
                    # crash GET /pages / GET /recent-changes for the
                    # *entire* wiki listing, not just that one page.
                    version=meta.get("ver") or "",
                    author=meta.get("author") or "",
                    date=meta.get("date") or "",
                    message=meta.get("log") or "",
                ),
            )
        return pages

    def page_exists(self, path: str) -> bool:
        rel_path = self._normalize_rel_path(path)
        return self._safe_exists(self._page_fs_path(rel_path), rel_path)

    def read_page(self, path: str) -> PageContent:
        rel_path = self._normalize_rel_path(path)
        page_path = self._page_fs_path(rel_path)
        history_path = self._history_fs_path(rel_path)

        with self._lock_for(rel_path):
            if not self._safe_exists(page_path, rel_path):
                raise PageNotFoundError(rel_path)

            # Read the live file directly rather than via SimpleRCS.checkout():
            # it's a real file on disk by design (GPC-185's "looks like a real
            # filesystem" goal), and HEAD reads are what SimpleRCS optimizes
            # for anyway, so this just skips a redundant file open. Version
            # metadata still comes from history, since the .md file has none.
            try:
                content = page_path.read_text(encoding="utf-8")
            except UnicodeDecodeError as exc:
                # Unlike get_backlinks()/get_link_graph() below (which scan
                # *every* page and can just skip a bad one and keep going),
                # this is a single-page read -- there's no other page to
                # fall back to, so this has to surface as a real, mapped
                # error instead of silently returning nothing or leaking an
                # unhandled 500 (found auditing this: this file is meant to
                # be "friendly to being opened directly in an editor, synced
                # via Dropbox/JuiceFS" -- see module docstring -- so a
                # non-UTF-8 .md file from some other tool is a real scenario,
                # not a hypothetical).
                raise PageEncodingError(rel_path, str(exc)) from exc
            except OSError as exc:
                # `_safe_exists()` just above only needs directory search/
                # traverse permission to succeed (a plain is_file() stat)
                # -- it says nothing about whether the file's own contents
                # are actually READABLE. A file that stat()s fine but can't
                # be opened (permissions restricted directly on the file
                # itself, not just a containing directory; a transient I/O
                # error from a network/FUSE mount hitting on open rather
                # than on stat) used to raise an uncaught PermissionError/
                # OSError straight out of this method -- this module's own
                # docstrings elsewhere already treat exactly this class of
                # failure as a real, supported scenario (see _safe_exists's
                # own comment), but this specific read was never given the
                # same StorageAccessError mapping every OTHER filesystem
                # touchpoint in this class has (found auditing this in
                # round 15). Concretely, this made tag_view()'s per-page
                # loop's own `except StorageAccessError` (added in round
                # 12 specifically for this failure class) dead code for
                # this trigger, since read_page() never actually raised
                # that type here.
                logger.error("read_page: permission/OS error reading %r: %s", rel_path, exc)
                raise StorageAccessError(rel_path) from exc
            meta = self._head_meta(history_path)

        return PageContent(
            path=rel_path,
            content=content,
            # `meta.get(key) or default`, not `meta.get(key, default)`: the
            # latter only falls back when `key` is *absent*, but a
            # corrupted SimpleRCS parse (see write_page's own comment on
            # the HEAD-detection bug this defends against) can return a
            # metadata dict where these keys are *present with an explicit
            # None value* instead of missing -- `.get(key, default)` would
            # pass that None straight through, which then fails schemas.py's
            # non-Optional `str` fields with an unmapped pydantic
            # ValidationError instead of degrading to an empty string the
            # same way a genuinely-missing key already does.
            version=meta.get("ver") or "",
            author=meta.get("author") or "",
            date=meta.get("date") or "",
            message=meta.get("log") or "",
        )

    # mccabe complexity here is inherent to RFC 7232 If-Match/If-None-Match
    # precondition semantics (see the branches' own extensive comments on
    # *why* each check exists, e.g. history-presence-vs-live-existence for
    # soft-deleted pages) plus SimpleRCS's own two-stage commit/checkout
    # error handling; splitting this into several smaller methods would
    # scatter a single, already-carefully-reasoned-about critical section
    # (held under one `with self._lock_for(rel_path):`) across multiple
    # call boundaries for no real readability gain.
    def write_page(  # noqa: C901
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
        history_path = self._history_fs_path(rel_path)
        page_path = self._page_fs_path(rel_path)

        # `_locked_for_write()`, not the bare `_lock_for(rel_path)` every
        # other method here uses -- found auditing this in round 34, see
        # that method's own docstring for the full reasoning: it also
        # holds every ANCESTOR prefix's lock, which is what actually
        # gives `_check_no_directory_collision()` below real mutual
        # exclusion against a concurrent write to a colliding path,
        # closing the race the sequential-only round-33 fix left open.
        with self._locked_for_write(rel_path):
            # Checked before ANYTHING else in this method -- including
            # before `history_exists` is even computed -- found auditing
            # this in round 33. See `_check_no_directory_collision`'s own
            # docstring for the full reasoning: this is the one check
            # that must run before `SimpleRCS(...)` is ever opened, since
            # everything from that point on (log/precondition-check/
            # commit) can durably succeed even though this exact
            # collision makes the LIVE write downstream impossible.
            self._check_no_directory_collision(rel_path, page_path, caller="write_page")
            # `_check_no_directory_collision()`'s own HISTORY-tree
            # counterpart -- found auditing this in round 40, see that
            # method's own docstring for the full reasoning (a DIFFERENT
            # collision from the one `_check_no_directory_collision()`
            # itself checks, not a duplicate). Same "as early as
            # possible, before SimpleRCS is ever opened" placement.
            self._check_no_history_directory_collision(rel_path)
            # Round 56, and here for the same "before SimpleRCS is ever
            # opened" reason as the two gates above: this one is about
            # text rather than paths, but it shares their defining
            # property -- once `commit()` has run there is no way back.
            #
            # `_for_simple_rcs(content)`, not the raw `content`, because
            # the stored form is what SimpleRCS scans: a CRLF page can
            # pass raw and carry a marker once the `\r` is folded
            # (measured). `author` and `message` go in raw -- SimpleRCS
            # writes them into the same block untransformed, and neither
            # is subject to the EOL policy that only applies to content.
            self._refuse_unstorable_text(
                rel_path,
                (("content", _for_simple_rcs(content)), ("author", author), ("message", message)),
            )

            # A page with no .srcs file yet has current_version == None,
            # full stop -- no need to open SimpleRCS to learn that. This
            # matters because SimpleRCS's own constructor creates the
            # history file as a side effect of merely *opening* it (see
            # simple_rcs.simple_rcs.SimpleRCS.__init__), so unconditionally
            # constructing one before checking preconditions -- the
            # original approach here -- left a permanent empty .srcs file
            # behind on every *rejected* write to a page that was never
            # created (a stale/wrong If-Match on a page a client thinks
            # exists is a completely normal pattern, not a corner case).
            # get_history() then treats that empty file as "this page has
            # history", so GET .../history returned 200 [] for a path
            # GET .../{path} correctly still 404s on -- settling the
            # precondition first closes that off instead of just papering
            # over the symptom.
            history_exists = self._safe_exists(history_path, rel_path)
            if history_exists:
                # Checked as early as possible, same as the live-file
                # check just below -- found auditing this in round 27:
                # every hard-link check in this class used to only ever
                # look at `page_path` (the live `.md` file), never
                # `history_path` (the `.srcs` file) -- see
                # `_refuse_if_hard_linked`'s own docstring for why a
                # hard-linked `.srcs` file is, if anything, a WORSE gap
                # than the live-file case this method already guarded.
                self._refuse_if_hard_linked(history_path, rel_path, what="history (.srcs) file")
            # Computed once, up front -- reused by both this early gate
            # (before SimpleRCS is even opened) and the "real
            # current_version" re-check further down, so the two agree on
            # what a live-but-history-less page's version is instead of
            # each carrying its own, easy-to-drift copy of the same
            # distinction.
            page_exists_live = self._safe_exists(page_path, rel_path)
            self._refuse_if_folder_takes_no_writes(page_path, rel_path)
            if page_exists_live:
                # Checked as early as possible -- before any precondition
                # gate, commit, or write -- see _refuse_if_hard_linked's
                # own extensive docstring (found auditing this in round
                # 23).
                self._refuse_if_hard_linked(page_path, rel_path)
                # RFC 6585 §3: an unconditional overwrite of content that
                # already exists is the lost-update problem, full stop.
                # Gated on `page_exists_live` -- the SAME atomic,
                # under-the-lock check every precondition branch below
                # uses, not a separate `page_exists()` call a caller could
                # race -- so this can't be defeated by the page appearing
                # between a check and this write.
                #
                # Deliberately NOT applied to creating a page that isn't
                # there: nothing can be lost on a fresh path, and requiring
                # a precondition there would break bulk import (the
                # linkBrain importer, docs/SPEC.md) for a conflict that
                # cannot occur.
                if require_precondition and if_match is None and if_none_match is None:
                    raise PreconditionRequiredError(rel_path)
            else:
                # found auditing this in round 47 -- see
                # `_check_no_composition_twin()`'s own docstring. The `else:`
                # is the whole safety argument, not a shortcut: this fires
                # ONLY on a create, so an existing page (twin or not) stays
                # writable and the read-then-write hot path never pays for
                # it. Placed here, before any `SimpleRCS(...)` is opened,
                # for the identical reason the two collision gates above sit
                # where they do -- merely opening SimpleRCS creates the
                # `.srcs` file as a side effect, so a refusal after that
                # point leaves a phantom history behind. Measured: a refusal
                # here leaves the tree byte-identical.
                #
                # The DIRECTORY gate runs first, and the order is deliberate:
                # a nested create makes the directories before the file, so
                # the outermost thing that would be newly created is the one
                # worth naming in the refusal. Reversing it would report the
                # leaf when the real collision is three segments up.
                self._check_no_directory_composition_twin(rel_path, caller="write_page")
                self._check_no_composition_twin(rel_path, page_path, caller="write_page")
            if not history_exists:
                # A page with no .srcs history yet can still have a real
                # live .md file with real content -- the "directly placed
                # on disk" scenario (Dropbox/JuiceFS sync, etc.) this
                # module's own docstring documents. Such a page's
                # effective version, for precondition purposes, is `""`
                # (matching exactly what read_page()/GET report: `""`
                # content version, `ETag: ""`) -- not unconditionally
                # None. Shared by both the If-None-Match and If-Match
                # checks right below so they agree on it.
                seed_version = "" if page_exists_live else None
                # If-Match checked BEFORE If-None-Match -- RFC 7232 §6's
                # fixed evaluation order (If-Match/If-Unmodified-Since,
                # THEN If-None-Match/If-Modified-Since), found auditing
                # this in round 24: the two used to be evaluated in the
                # opposite order, which doesn't change whether a request
                # with both headers set is ultimately accepted (either
                # both preconditions pass, or -- if either fails -- some
                # PageConflictError is raised either way), only WHICH
                # precondition's failure gets reported when BOTH fail at
                # once. Evaluating If-None-Match first meant its failure
                # (which always hardcodes `expected_version=None`, since
                # If-None-Match has no single "expected" version the way
                # If-Match does) was the one raised and reported, even
                # though If-Match -- the precondition RFC 7232 says must
                # be evaluated, and therefore surfaced, first -- was ALSO
                # failing and carried the client's actual expected version
                # via `_normalized_expected_version(if_match)`.
                if if_match is not None:
                    # NOT unconditionally False/None (`seed_version`,
                    # computed above, is `""` whenever the live .md file
                    # exists -- see this block's own opening comment):
                    # RFC 7232 §3.1 is explicit that "*" "MUST" succeed
                    # whenever the resource has ANY current representation
                    # -- and a client that GETs this exact page and PUTs
                    # back `If-Match: ""` (faithfully echoing the ETag it
                    # just received) is doing exactly the textbook
                    # optimistic-concurrency dance this precondition
                    # mechanism exists to support. Before this fix, BOTH of
                    # those were rejected with a spurious 412 (found
                    # auditing this in round 13) -- the mirror-image
                    # "history present, live file soft-deleted" case the
                    # re-check further below already guards for (round 10)
                    # -- this was the one remaining ordering never given
                    # the same treatment. Only a genuinely nonexistent page
                    # (page_exists_live False, no representation at all)
                    # still unconditionally fails every If-Match, including
                    # "*", per that same RFC section.
                    if not _if_match_satisfied(if_match, seed_version):
                        raise PageConflictError(
                            rel_path,
                            expected_version=_normalized_expected_version(if_match),
                            current_version=seed_version,
                        )
                if if_none_match is not None and not _if_none_match_satisfied(if_none_match, seed_version):
                    raise PageConflictError(rel_path, expected_version=None, current_version=seed_version)

            try:
                history_path.parent.mkdir(parents=True, exist_ok=True)
                rcs = self._open_history(history_path)
            except OSError as exc:
                # Most commonly: this path collides with an existing page
                # used as a directory prefix (e.g. 'foo.md' then
                # 'foo.md/bar.md'), or a segment/OS name-length limit was
                # hit despite _normalize_rel_path's own headroom check.
                #
                # str(exc) is logged, not put in the client-facing message:
                # OSError's text includes the real absolute filesystem path
                # (self.root resolved), and every other InvalidPagePathError
                # in this file is careful to only ever echo back the
                # client-already-knows-it rel_path -- found auditing this,
                # the client was getting the server's absolute WIKI_ROOT path
                # (deployment layout, OS username, temp-dir naming, etc.) in
                # a plain 400 response.
                logger.error("write_page: filesystem rejected history path for %r: %s", rel_path, exc)
                raise InvalidPagePathError(rel_path, "filesystem rejected this path (see server logs)") from exc
            except ValueError as exc:
                # SimpleRCS's own constructor does real v2-header parsing
                # on an EXISTING .srcs file and raises a bare ValueError
                # (not OSError, not SimpleRCSCorruptionError) for a
                # malformed header it can't make sense of -- e.g. a
                # `hash_algo=` value hashlib doesn't recognize (found
                # auditing this in round 23; same underlying SimpleRCS
                # behavior get_version()/diff_versions() already catch
                # incidentally via their own round-21 `except (KeyError,
                # ValueError)` guard, which happens to sit in the same try
                # block as their own SimpleRCS(...) construction -- this
                # site never got the equivalent treatment). Distinct from
                # the `except OSError` branch just above (that one is
                # about the PATH itself being rejected by the filesystem;
                # this one is about the EXISTING FILE's own content being
                # unparseable) -- mapped to StorageCorruptionError, not
                # InvalidPagePathError, to match every sibling
                # SimpleRCS-corruption check in this class.
                logger.error("write_page: SimpleRCS raised ValueError opening history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc

            try:
                existing = rcs.log(limit=1) if history_exists else []
                if existing:
                    # Defense against the same SimpleRCS HEAD-detection
                    # false-positive bug get_history()/get_version()/
                    # diff_versions() already detect at read time (see
                    # get_history()'s own extensive comment) -- applied
                    # here too, to this method's OWN pre-commit HEAD peek.
                    # Without this, write_page() blindly trusted whatever
                    # rcs.log(limit=1) returned as the true current_version
                    # -- including a corrupted phantom entry (blank
                    # author/date, per SimpleRCS's own documented
                    # corruption shape) left behind by an EARLIER write
                    # that itself failed and correctly aborted via the
                    # content.strip()/stored_content.strip() check further
                    # below -- because that check catches the corruption
                    # only AFTER rcs.commit() has already durably written
                    # it (SimpleRCS exposes no "undo last commit"
                    # operation, same limitation the sibling OSError
                    # branches document). Trusting that poisoned peek had
                    # two real consequences (found auditing this in
                    # round 19, reproduced end-to-end): a client's
                    # entirely accurate `If-Match` was wrongly rejected
                    # with a 412 reporting the phantom's blank
                    # current_version instead of the real one, AND a
                    # subsequent PLAIN write (no If-Match) would silently
                    # commit on top of the poisoned base, producing a
                    # duplicate/colliding version number with an
                    # unrelated earlier commit -- corrupting the history
                    # get_version()/get_history() then permanently 500 on
                    # for this page. Refusing to trust the peek here, at
                    # the source, stops the corruption from ever
                    # propagating into a NEW write's own bookkeeping.
                    if not (existing[0].get("author") or existing[0].get("date")):
                        logger.error(
                            "write_page: HEAD entry for %r looks corrupted (blank author "
                            "and date) -- likely SimpleRCS's HEAD-detection false-positive "
                            "bug, refusing to trust it as the current version",
                            rel_path,
                        )
                        raise StorageCorruptionError(
                            rel_path,
                            "the page's current history entry appears corrupted and cannot "
                            "be safely written over -- contact an administrator if this persists",
                        )
                    current_version = existing[0]["ver"]
                elif not existing and page_exists_live:
                    # No COMMITS to derive a version from (`existing` is
                    # empty), but the live .md file exists -- same ""
                    # (empty-string) version read_page()/GET's ETag already
                    # report for this exact case, kept consistent with this
                    # function's own earlier If-Match/If-None-Match gate
                    # above (before SimpleRCS was even opened), which makes
                    # the identical distinction on the same
                    # page_exists_live value. NOT folded into the bare
                    # `else: None` branch below -- that one is for a page
                    # that plainly doesn't exist at all (no commits AND no
                    # live file), which is a genuinely different, still-None
                    # case.
                    #
                    # Checks `not existing`, NOT `not history_exists` --
                    # found auditing this in round 39. `history_exists`
                    # only asks "does a `.srcs` FILE exist on disk", not
                    # "does it have any commits" -- a `.srcs` file can
                    # exist with a valid v2 header but zero commits (this
                    # is literally what SimpleRCS's own constructor
                    # produces the moment it opens a not-yet-existing path,
                    # see `_remove_stray_zero_commit_history_file`'s own
                    # docstring for how that state normally gets cleaned
                    # up -- but it can also survive as a documented
                    # "narrow residual risk" after a second cleanup
                    # failure, or arrive pre-formed via this module's own
                    # "friendly to Dropbox/JuiceFS sync" design goal). The
                    # OLD `not history_exists` condition treated THAT exact
                    # state -- history_exists True, existing empty,
                    # page_exists_live True -- as falling through to the
                    # `else: None` branch below instead of here, even
                    # though the live page genuinely exists and
                    # read_page()/GET report its version as `""`, not
                    # `None`. Two concrete, confirmed consequences: (1) a
                    # client's `If-None-Match: *` (create-only) trivially
                    # "succeeded" against `current_version=None` (RFC 7232's
                    # "no representation exists" case), silently
                    # overwriting the page's real, live content instead of
                    # 412ing; (2) a client faithfully echoing the page's
                    # own real ETag (`If-Match: ""`) was wrongly rejected
                    # with 412, since `_if_match_satisfied` unconditionally
                    # returns False whenever `current_version` is `None`.
                    current_version = ""
                else:
                    current_version = None

                # Re-checked here (not just above) because this is the
                # branch that has a *real* current_version to compare
                # against when history_exists was already True on entry.
                # Create-only precondition is tied to the *live* page, not
                # to history presence: delete_page() intentionally leaves a
                # tombstone commit behind, so history presence alone would
                # wrongly treat a soft-deleted page as "still existing" and
                # block recreating it. `page_exists_live` itself was
                # already computed once, up front, before this method even
                # opened SimpleRCS -- not recomputed here, since nothing
                # mutates it in between and this whole method already runs
                # under `self._lock_for(rel_path)`.
                #
                # If-Match checked BEFORE If-None-Match -- RFC 7232 §6's
                # fixed evaluation order, same fix and reasoning as this
                # method's other precondition gate above (found auditing
                # this in round 24; see that gate's own extensive comment
                # for the full reasoning on why this only changes WHICH
                # precondition's failure gets reported when both fail at
                # once, not whether the request succeeds).
                if if_match is not None:
                    # `current_version if page_exists_live else None`, not
                    # bare `current_version` -- a soft-deleted page (live
                    # .md file gone, but delete_page()'s tombstone commit
                    # still makes history's current_version non-None) must
                    # NOT satisfy any If-Match value, including "*". This is
                    # the exact same "history presence != page exists"
                    # principle the If-None-Match check right below this
                    # one already applies (see its own comment) -- found
                    # auditing this in round 10: this branch was never
                    # given the same treatment, so `If-Match: *` incorrectly
                    # succeeded against a soft-deleted page and silently
                    # resurrected/overwrote it, when RFC 7232 §3.1's "*"
                    # ("the resource currently has ANY representation") is
                    # exactly false for one. The *reported* current_version
                    # in the exception below stays the real history value
                    # either way -- only the satisfaction check itself needs
                    # the live-existence gate.
                    if not _if_match_satisfied(if_match, current_version if page_exists_live else None):
                        raise PageConflictError(
                            rel_path,
                            expected_version=_normalized_expected_version(if_match),
                            current_version=current_version,
                        )
                # `_if_none_match_satisfied`, not a bare `if_none_match ==
                # "*"` check: that only ever implemented the wildcard
                # create-only case -- a client sending a specific-etag
                # `If-None-Match: "<etag>"` (valid per the same RFC 7232
                # §3.2 grammar, just a narrower/more theoretical case since
                # typical wiki clients only ever send the wildcard form)
                # was silently ignored, the write proceeding unconditionally
                # as if the header were absent (found auditing this in
                # round 13 -- see _if_none_match_satisfied's own docstring).
                if if_none_match is not None and not _if_none_match_satisfied(
                    if_none_match,
                    current_version if page_exists_live else None,
                ):
                    raise PageConflictError(rel_path, expected_version=None, current_version=current_version)

                # `captured` says whether the call below committed the live
                # file's own content as a version of its own -- either as
                # this page's first real version, or as a record of an
                # out-of-band edit history didn't know about.
                #
                # Together with `existing` (a HEAD that was already there
                # on entry) this is what tells the no-op guard further down
                # whether there is any HEAD to compare against at all --
                # neither flag alone covers both cases, and `history_exists`
                # covers neither: a `.srcs` file can exist with zero commits
                # (see the `current_version = ""` branch above), and in that
                # state there is no HEAD even though the file is right there
                # on disk.
                #
                # The whole out-of-band-capture rule lives in
                # `_capture_out_of_band_content()`, shared verbatim with
                # `delete_page()` and `reconcile()` -- see that method for
                # what it does and why. Three copies of a rule about not
                # losing data is three chances for one of them to drift
                # from the other two.
                capture_status = self._capture_out_of_band_content(
                    rcs,
                    rel_path=rel_path,
                    page_path=page_path,
                    history_path=history_path,
                    existing=existing,
                    history_exists=history_exists,
                    page_exists_live=page_exists_live,
                    caller="write_page",
                    corruption_detail=(
                        "the page's pre-existing content appears to trigger a storage "
                        "engine bug and could not be safely preserved -- this edit was "
                        "not applied; contact an administrator to recover the original "
                        "content directly from disk before retrying"
                    ),
                )
                captured = capture_status.status == "captured"

                # Re-checked here, immediately before the actual mutating
                # commit -- same reasoning as `_atomic_write()`'s own
                # hard-link recheck right before its rename (round 24):
                # everything between the early check at the top of this
                # method (mkdir, opening SimpleRCS, `rcs.log()`, the
                # precondition checks, and -- on the seed-commit branch
                # above -- a full extra commit/checkout round trip) is
                # real I/O, not instantaneous, so a hard link created by
                # something OUTSIDE this class's API during that window
                # would otherwise be invisible to a check that already ran
                # and passed.
                #
                # Called UNCONDITIONALLY, not gated on the stale
                # entry-time `history_exists` flag the way an earlier
                # version of this fix was -- found auditing this in round
                # 31: `history_exists` being False at entry only means
                # `history_path` didn't exist BEFORE this method started;
                # it says nothing about whether it exists NOW. When the
                # seed-commit branch above runs (the documented "live
                # .md file exists, no .srcs yet" case, e.g. a Dropbox/
                # JuiceFS-synced page), `SimpleRCS(str(history_path))`'s
                # own constructor already physically created the file,
                # and the seed commit itself durably wrote real content
                # to it -- real, non-instantaneous I/O, during which an
                # external process outside this API's control (this
                # class's own docstring cites `rsync -a
                # --link-dest=...` incremental backups as a realistic,
                # non-contrived trigger) could hard-link to it, exactly
                # the same TOCTOU window this recheck exists to close
                # everywhere else. `_refuse_if_hard_linked()` itself
                # already degrades to a no-op on a stat() failure (a
                # genuinely-nonexistent path), so calling it
                # unconditionally here is always safe, never a new
                # false-positive source for the (vanishingly rare) case
                # where neither branch above ever created the file at all.
                self._refuse_if_hard_linked(history_path, rel_path, what="history (.srcs) file")
                # No-op guard: a write whose content already matches HEAD
                # byte-for-byte commits nothing and leaves the version
                # number where it is.
                #
                # SimpleRCS itself has no such check -- `commit()` always
                # appends a new HEAD block and always bumps the version,
                # even when the reverse delta it computes for the old one
                # is empty (verified directly against the installed
                # simple_rcs package). So without this, a read-then-write
                # round trip that changed nothing produces a real version
                # whose diff against its parent is empty, and that phantom
                # is not cosmetic: it lands in `get_history()`, and -- via
                # `get_recent_changes()`, which has no index to filter it
                # out of and reports whatever the history says -- in the
                # wiki-wide activity feed a human reads. A handful of those
                # make "what changed recently" useless, which is the one
                # question that view exists to answer.
                #
                # The trigger this is actually for is agents: read the
                # page, decide nothing needs changing, PUT the body back
                # unmodified. Humans rarely hit Save on an untouched page;
                # an API client doing read-decide-write does it constantly.
                #
                # Compared against `checkout()` (what history says HEAD
                # is), NOT against the live .md file. The capture branch
                # above now commits any drift between those two BEFORE
                # this point, so in the common case they agree by the time
                # this runs -- but "in the common case" is not "always",
                # and this must stay correct in the gaps that branch
                # deliberately leaves: a live file that isn't valid UTF-8
                # (captured as nothing, by design), and a page with no
                # live file at all (a soft-deleted page being rewritten,
                # where the capture branch never runs). Comparing against
                # HEAD is very nearly the definition of "would this commit
                # change anything" -- comparing against the file would be a
                # different question that happens to coincide -- and it is
                # exactly that in every case except one, the tombstone,
                # which the log check below covers.
                #
                # This is also why this skips only the COMMIT and still
                # falls through to the `_atomic_write()` below:
                # `read_page()` serves the .md file, not `checkout()`, so
                # returning early here would make a PUT that reported
                # success followed by a GET hand back the old file content
                # instead of what was just written. Skipping the commit is
                # the whole point; skipping the file write would be a
                # silently-dropped write.
                #
                # Deliberately placed AFTER both precondition gates above:
                # If-Match/If-None-Match are about the version the client
                # believed it was writing against, not about whether the
                # bytes ended up differing, so a no-op write carrying a
                # stale If-Match must still be rejected as a conflict
                # rather than quietly "succeeding" because there happened
                # to be nothing to write.
                #
                # HEAD's LOG is read alongside its content, because content
                # equality alone gets one case wrong -- found auditing this
                # in round 47. Both tombstones this storage writes
                # (`delete_page()`'s `[deleted]`, `move_page()`'s `[moved
                # to ...]`) commit EMPTY content, so recreating a
                # soft-deleted or moved-away page with `content=""` (an
                # ordinary input, not a contrived one -- the round-33
                # comment further down uses that exact `PUT` as its own
                # trigger) compared equal to HEAD and took this branch. It
                # is the one shape where the commit WOULD change something
                # comparing against HEAD cannot see: whether the page
                # exists. Nothing was recorded, and the returned
                # `PageContent` described the caller's brand-new page
                # (`created=True`) as version 1.1 by whoever deleted it,
                # with the message `[deleted]` -- which is also
                # what `get_history()` still showed at HEAD, and what
                # `get_recent_changes()` (the very feed this guard exists
                # to keep readable) reported for a page that was now live.
                #
                # Gated on the tombstone SHAPE -- the marker log together
                # with the empty content both tombstones commit (round 48;
                # see `_is_tombstone_head`, and the measured unbounded
                # phantom versions the marker alone let a caller-supplied
                # `message="[deleted]"` produce) -- and not on "no live
                # file": a page whose `.md` was removed out of band still
                # has a HEAD that accurately describes its content, so
                # rewriting that exact content is a genuine no-op and must
                # stay one.
                head_entry = rcs.log(limit=1)[0] if (existing or captured) else None
                head_content = rcs.checkout() if head_entry is not None else None
                # `_for_simple_rcs(content)`, not `_with_simple_rcs_eol(
                # content)` -- round 47 added the `\r`-folding half of
                # "what SimpleRCS will actually store" (see
                # `_without_cr`'s docstring). Both this guard and the
                # `rcs.commit()` below have to apply it, and apply the
                # same one: HEAD comes back LF-canonical, so comparing a
                # CRLF input against it raw reports a difference that
                # isn't one and commits a version whose diff against its
                # parent is empty.
                if (
                    head_entry is not None
                    and head_content == _for_simple_rcs(content)
                    and not _is_tombstone_head(head_entry.get("log") or "", head_content or "")
                ):
                    # HEAD as just read, not the `current_version` computed
                    # further up: on the capture branch that value predates
                    # the capture commit, so reusing it would report a
                    # version this page no longer has. Reading HEAD back
                    # covers both
                    # cases with one code path, and hands the return value
                    # below the same `meta` shape the commit branch builds.
                    meta = head_entry
                    new_version = meta["ver"]
                    stored_content = head_content
                    # `or ""` here, `or author`/`or message` on the commit
                    # branch below -- the two branches genuinely need
                    # different fallbacks, and sharing one was wrong (found
                    # auditing this in round 47). On THIS branch `meta` is the
                    # EXISTING head, which this call did not write: an empty
                    # stored log -- the default for every write made without a
                    # message, so the common case rather than an edge -- fell
                    # through the shared `or` to the CALLER's message, and the
                    # 200 body then described a commit that was never made.
                    # `read_page()` on the same page one line later reports
                    # `""`, so a PUT and the GET after it contradicted each
                    # other. Same reasoning for `author`: the caller of a
                    # no-op write is not the author of the version it reports.
                    stored_author = meta.get("author") or ""
                    stored_message = meta.get("log") or ""
                else:
                    new_version = rcs.commit(_without_cr(content), author=author, log=message)
                    # SimpleRCS may normalize content (e.g. appends a trailing
                    # newline for text — see SimpleRCS.commit's EOL policy), so
                    # read HEAD back rather than trusting the input we sent it:
                    # the .md file on disk must match exactly what history says
                    # version `new_version` is.
                    stored_content = rcs.checkout()
                    meta = rcs.log(limit=1)[0]
                    # `or`, not the dict's own default arg -- see read_page's
                    # comment on why (a present-but-None value must fall
                    # through too, not just an absent key). Falling back to
                    # what this call just committed is correct HERE and only
                    # here: `meta` is that very commit.
                    stored_author = meta.get("author") or author
                    stored_message = meta.get("log") or message
            except SimpleRCSCorruptionError as exc:
                logger.error("write_page: SimpleRCS reported corrupted history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc
            except OSError as exc:
                # SimpleRCS's own commit()/checkout()/log() operate on a
                # real open file handle (self.stream.write()/read()/seek()/
                # truncate() -- verified directly against the installed
                # simple_rcs package: no internal try/except around any of
                # it, and SimpleRCSCorruptionError above is raised only for
                # malformed-delta *parsing* failures, never I/O failures)
                # -- a disk-full write, or a transient I/O error on a
                # synced/network-mounted directory (both scenarios this
                # module's own docstring already treats as real, not
                # contrived), can raise a bare OSError here that nothing in
                # this file used to catch, unlike the surrounding
                # filesystem touchpoints (mkdir, page_path.read_text/
                # unlink, _atomic_write, _safe_exists/_head_meta's own stat
                # calls) this same file goes out of its way to guard
                # (found auditing this in round 17). Mapped the same way
                # every other filesystem-access failure in this class is:
                # StorageAccessError, not left to crash as an unmapped
                # exception past this API's {"detail": ...} contract.
                logger.error("write_page: OS error writing history for %r: %s", rel_path, exc)
                raise StorageAccessError(rel_path) from exc
            finally:
                self._close_in_finally(rcs, rel_path)

            # Defense against a known SimpleRCS bug, not paranoia: SimpleRCS
            # locates its own HEAD block by scanning the raw .srcs bytes for
            # the literal marker "ver @", but that same 5-byte substring can
            # occur *inside ordinary @-escaped content* -- '@' is escaped to
            # '@@', so any text containing a word ending in "...ver"
            # immediately followed by an "@mention" (e.g. "whoever @admin",
            # "changelog: version @2") makes the scanner false-positive
            # match inside the content field itself. When that happens the
            # commit/checkout/log round trip above doesn't raise anything --
            # it silently "succeeds" with checkout() returning truncated
            # (often empty) content and log() entries with author/date/log
            # fields explicitly None. Found auditing this: verified directly
            # against the installed simple_rcs package, not speculation.
            # Rather than persist/return that silently, catch the one
            # unambiguous symptom every trigger case shares -- real,
            # non-whitespace input coming back empty -- and fail loudly
            # instead. This can't fix the underlying bug (that's inside a
            # third-party dependency this project doesn't own), but it can
            # stop this process from writing corrupted data to disk and
            # telling the caller it succeeded. Note this doesn't undo the
            # .srcs commit itself -- SimpleRCS doesn't expose an "undo last
            # commit" operation, and by this point rcs.commit() has already
            # durably written it (same "no rollback" limitation the sibling
            # OSError branch below already documents) -- so a later read of
            # this exact version will still hit the same corrupted parse;
            # what this DOES stop is the live .md file getting overwritten
            # with the wrong content and the caller being told it worked.
            if content.strip() and not stored_content.strip():
                logger.error(
                    "write_page: commit() for %r returned empty content from checkout() despite "
                    "non-empty input -- looks like SimpleRCS's HEAD-detection false-positive bug, "
                    "not persisting the corrupted result",
                    rel_path,
                )
                raise StorageCorruptionError(
                    rel_path,
                    "the write appears to have been silently corrupted by the underlying storage "
                    "engine (content came back empty) -- not saved; please retry, ideally rephrasing "
                    "any text near an '@' mention",
                )
            elif not content.strip() and not (meta.get("author") or meta.get("date")):
                # Closes a gap in the check just above -- found auditing
                # this in round 33. The `content.strip() and not
                # stored_content.strip()` check can only ever notice
                # this bug via ONE unambiguous symptom: real,
                # non-whitespace INPUT coming back empty -- so it's
                # unconditionally skipped whenever the caller's own new
                # content is itself blank/whitespace-only (`content`
                # itself is already falsy, both sides of `and` are moot).
                # But the SAME underlying SimpleRCS bug can just as
                # easily be triggered by the `author` or `message`
                # fields instead -- both get written into the identical
                # raw .srcs block, through the identical `codec.escape()`
                # call `content` itself goes through -- silently
                # corrupting THIS commit's own metadata (author/date
                # coming back `None`) while `checkout()` still correctly
                # returns the empty content the check above is looking
                # at, so nothing notices anything went wrong. Checked the
                # same way `get_version()` already checks a HISTORICAL
                # entry for this exact signature at read time: a real
                # commit ALWAYS has a non-blank author (this parameter is
                # required, defaulting no lower than "anonymous" via
                # `dependencies.get_author`) and date, so both coming
                # back blank together with blank content is SimpleRCS's
                # own documented corrupted-parse shape, not a legitimate
                # "someone saved an empty page" case. Concrete, ordinary
                # (non-adversarial) trigger: `PUT` with `content=""` and
                # `X-Wiki-Author: "whoever @admin"` -- looked like a
                # clean 201 before this fix, but permanently bricked the
                # page's history (`get_history()`/`get_version()` 500 on
                # it forever after).
                logger.error(
                    "write_page: commit() for %r returned a corrupted metadata entry (blank "
                    "author and date) for blank/whitespace-only content -- likely SimpleRCS's "
                    "HEAD-detection false-positive bug triggered by the author or message field, "
                    "not persisting the corrupted result",
                    rel_path,
                )
                raise StorageCorruptionError(
                    rel_path,
                    "the write appears to have been silently corrupted by the underlying storage "
                    "engine (the commit's metadata came back blank) -- not saved; please retry, "
                    "ideally rephrasing any text near an '@' mention in the author or message",
                )

            try:
                page_path.parent.mkdir(parents=True, exist_ok=True)
                # `rel_path` passed through so `_atomic_write()` can
                # re-check `_refuse_if_hard_linked()` itself, immediately
                # before its own rename -- see that method's own comment
                # (round 24) for why that's strictly tighter than checking
                # here instead.
                # `witness` -- round 51 -- is the identity of the live file
                # `_capture_out_of_band_content()` read at the top of this
                # method, so `_atomic_write()` can refuse to rename over a
                # file that is no longer that one. See its own comment
                # immediately before the rename.
                self._atomic_write(
                    page_path,
                    stored_content,
                    rel_path,
                    witness=capture_status.witness,
                    committed_version=new_version,
                )
            except StorageCorruptionError:
                # `_atomic_write()`'s own re-check (round 24) -- propagated
                # as-is, not wrapped: unlike the `except OSError` branch
                # below (a generic filesystem failure this method
                # translates into its own client-facing message), this
                # exception's own message from `_refuse_if_hard_linked()`
                # is already the correct, specific, client-facing
                # explanation. Same ".srcs already committed, .md write
                # aborted, no rollback" desync as every sibling branch here
                # -- unavoidable given SimpleRCS exposes no "undo last
                # commit" operation (see module docstring).
                raise
            except OSError as exc:
                # The .srcs commit above already succeeded and is durable
                # (SimpleRCS.commit() writes+truncates the real file handle,
                # flushed by _close()) — .srcs and .md are now out of sync
                # for this page. There's no rollback here (see module
                # docstring); at minimum, make that loud rather than a bare
                # unmapped 500.
                logger.error(
                    "write_page: committed version %s to history for %r but failed to write "
                    "the live page file (%s) -- .srcs and .md are now out of sync for this page",
                    new_version,
                    rel_path,
                    exc,
                )
                # See the sibling except OSError branch above for why
                # str(exc) stays out of the client-facing message (it
                # contains the real absolute filesystem path).
                raise InvalidPagePathError(rel_path, "filesystem rejected this path (see server logs)") from exc

        return PageContent(
            path=rel_path,
            content=stored_content,
            version=new_version,
            # Both computed inside the branch that knows what `meta` IS --
            # this call's own commit, or the untouched head a no-op left in
            # place. See those two branches' own comments.
            author=stored_author,
            # `or`, not the dict's own default arg -- see read_page's
            # comment on why (a present-but-None value must fall through
            # too, not just an absent key). No caller-supplied fallback to
            # get wrong: a date is only ever what history recorded.
            date=meta.get("date") or "",
            message=stored_message,
            # `page_exists_live` -- the SAME atomic, under-the-lock
            # existence check this method already computed (and needed)
            # for its own precondition/version logic, near the top of this
            # method -- not a fresh check, and not something recomputed
            # after the write. See PageContent.created's own docstring
            # (storage/base.py) for the round-39 finding this surfaces a
            # fix for.
            created=not page_exists_live,
        )

    # mccabe complexity here is inherent to the same real branching logic
    # write_page()'s own noqa above is justified by: the seed-before-
    # tombstone precondition shape, SimpleRCS's two-stage commit/checkout
    # error handling, and (round 17) the filesystem-touchpoint OSError
    # guards mirroring write_page's own -- splitting this into several
    # smaller methods would scatter a single, already-carefully-reasoned-
    # about critical section (held under one `with self._lock_for(rel_path):`)
    # across multiple call boundaries for no real readability gain.
    def delete_page(  # noqa: C901
        self,
        path: str,
        *,
        author: str,
        if_match: str | None = None,
        require_precondition: bool = False,
    ) -> None:
        rel_path = self._normalize_rel_path(path)
        page_path = self._page_fs_path(rel_path)
        history_path = self._history_fs_path(rel_path)
        # Round 56. A delete commits a tombstone whose content is always
        # "", so `author` is the only caller-supplied text in the block --
        # and it is enough on its own. Measured: `delete_page(author=
        # "whoever @admin")` on an ordinary page raises (the round-33
        # post-commit check sees the blank metadata) but leaves the page
        # in a state where `get_history`, `write_page` and `delete_page`
        # itself all raise from then on. The page becomes undeletable by
        # the very call that was trying to delete it, with no way back
        # inside the app -- refusing before the commit is what keeps the
        # page ordinary and deletable. No lock needed: this reads only the
        # caller's own arguments.
        self._refuse_unstorable_text(rel_path, (("author", author),))

        # `_locked_for_write()`, not the bare `_lock_for(rel_path)` this
        # used to read -- found auditing this in round 36. Round 35's own
        # `_remove_empty_ancestor_directories()` cleanup (called near the
        # end of this method, after the live file is unlinked) removes
        # `page_path.parent` and any further-up now-empty ancestor
        # directories -- but with only `_lock_for(rel_path)` held, nothing
        # serializes that `rmdir()` against a CONCURRENT `write_page()` to
        # an unrelated SIBLING page under the same parent directory
        # (`_locked_for_write()` is the mechanism round 34 introduced
        # specifically to close this exact class of cross-path race for
        # write-vs-write; delete_page() never joined it). Concretely: if
        # `write_page("foo.md/baz.md", ...)` has already durably committed
        # its `.srcs` history (that happens well before its own live-file
        # `mkdir()`/temp-file write) at the exact moment
        # `delete_page("foo.md/bar.md", ...)` finds `root/foo.md/` newly
        # empty and calls `rmdir()` on it, the concurrent write's own
        # temp-file write then fails with `FileNotFoundError` (the
        # directory just vanished out from under it) -- mapped to a
        # misleading 400 `InvalidPagePathError`, while its `.srcs` commit
        # is already permanently recorded: a real page, correctly
        # requested, ends up 404ing forever with an orphaned phantom
        # history entry. Acquiring the SAME ancestor-prefix locks
        # `write_page()` already holds for the identical directory-prefix
        # relationship closes this the same way round 34 already closed
        # it for write-vs-write.
        with self._locked_for_write(rel_path):
            # NOT an early `raise PageNotFoundError` the way this used to
            # read -- moved below the If-Match precondition block instead
            # (found auditing this in round 21). RFC 7232 §3.1/§4.2
            # requires a failed If-Match precondition to respond 412
            # regardless of whether the target resource currently has a
            # representation at all (a specific version, or the wildcard
            # `*`, can never be satisfied by "no representation exists"
            # either) -- write_page() gets this right (its own precondition
            # gate evaluates If-Match against `current_version = None` for
            # a page that doesn't exist yet, so `PUT .../ghost.md` with any
            # If-Match correctly 412s, and round 10's fix already covers
            # the identical soft-deleted-page case for PUT too), but this
            # method raised PageNotFoundError -- a plain 404 -- as its
            # very first check, before if_match was examined at all. A
            # DELETE with an If-Match header against a page that has
            # never existed, or one that's already been soft-deleted,
            # used to always 404 no matter what the header said, instead
            # of the 412 RFC 7232 requires -- a genuine cross-endpoint
            # inconsistency with PUT's own handling of the identical
            # resource states on the identical page.
            page_exists_live = self._safe_exists(page_path, rel_path)
            if page_exists_live:
                self._refuse_if_folder_takes_no_writes(page_path, rel_path)
                # Checked as early as possible -- before If-Match is even
                # evaluated, let alone any commit/unlink -- same fix and
                # reasoning as write_page()'s own identical call (see
                # _refuse_if_hard_linked's own extensive docstring, found
                # auditing this in round 23). Deliberately ahead of the
                # If-Match precondition block below too: a hard-linked
                # page can't be safely deleted regardless of what If-Match
                # says, so a 412 here would misleadingly suggest a
                # "correct" If-Match value could make the request
                # succeed, when the real problem is unrelated to
                # versioning at all.
                self._refuse_if_hard_linked(page_path, rel_path)
                # Same RFC 6585 §3 gate write_page() applies, for the same
                # reason and against the same atomic under-the-lock
                # existence check. Deleting a page you never read discards
                # someone else's work exactly as thoroughly as overwriting
                # it -- more so, since there is no new content left behind
                # for anyone to notice the loss from. No `if_none_match`
                # counterpart here: "delete only if it does not exist" is
                # not an operation.
                if require_precondition and if_match is None:
                    raise PreconditionRequiredError(rel_path, operation="delete")

            # history_path.exists() checked *before* constructing SimpleRCS
            # -- same reason write_page does (see its own comment): the
            # constructor creates the file as a side effect of merely
            # opening it, so this has to be captured first to know whether
            # there's genuinely no prior history to seed.
            history_existed = self._safe_exists(history_path, rel_path)
            if history_existed:
                # Checked as early as possible, same as the live-file
                # check just above -- found auditing this in round 27, see
                # `_refuse_if_hard_linked`'s own docstring for the full
                # reasoning (a hard-linked `.srcs` file is, if anything, a
                # WORSE gap than the live-file case this method already
                # guarded, since SimpleRCS.commit() mutates it in place
                # rather than via an atomic rename).
                self._refuse_if_hard_linked(history_path, rel_path, what="history (.srcs) file")
            # `_check_no_directory_collision()`'s HISTORY-tree counterpart
            # -- found auditing this in round 40, see that method's own
            # docstring for the full finding this closes. Placed right
            # before `SimpleRCS(...)` opens, same as write_page()'s own
            # call: this is EXACTLY the scenario the comment on the
            # `except OSError` branch just below already described as a
            # real trigger ("a DIFFERENT, unrelated page's nested history
            # path required this page's own flat history-file path to be
            # a directory") -- that comment documented the SYMPTOM (a
            # clean 400) without anything ever having PREVENTED the
            # underlying collision, or warning that -- unlike most 400s --
            # this one can be PERMANENT (delete_page() never removes
            # `.srcs` history, so deleting the squatting page doesn't free
            # the directory it created).
            self._check_no_history_directory_collision(rel_path)
            try:
                history_path.parent.mkdir(parents=True, exist_ok=True)
                rcs = self._open_history(history_path)
            except OSError as exc:
                # Same guard as write_page()'s identical construction (see
                # that call's own comment) -- this one was the sole
                # remaining unguarded copy of it (found auditing this in
                # round 17). The one collision shape that used to reach
                # here unprevented is now caught earlier, by
                # `_check_no_history_directory_collision()` just above
                # (round 40) -- this handler now only catches genuinely
                # OTHER filesystem-rejection reasons (permissions, OS path
                # length limits despite `_normalize_rel_path`'s own
                # headroom check, etc.).
                logger.error("delete_page: filesystem rejected history path for %r: %s", rel_path, exc)
                raise InvalidPagePathError(rel_path, "filesystem rejected this path (see server logs)") from exc
            except ValueError as exc:
                # Same guard, and same reasoning, as write_page()'s
                # identical fix (see that call's own extensive comment) --
                # found auditing this in round 23.
                logger.error("delete_page: SimpleRCS raised ValueError opening history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc
            try:
                # current_version peeked the same way write_page()'s own
                # precondition gate does: a page WITH history uses its
                # peeked HEAD version (checked for the same blank-
                # author+date corruption signature write_page()'s own peek
                # was hardened against, so a corrupted HEAD can't be
                # silently trusted here either); a live page with no
                # history yet has version "" (matching read_page()/GET's
                # own ETag for that exact case); a page that has never
                # existed at all has no version to speak of, `None`.
                #
                # Computed UNCONDITIONALLY -- not nested inside
                # `if if_match is not None:` the way this used to read --
                # found auditing this in round 32: the corruption check
                # this peek performs is the ONLY thing standing between a
                # page whose history is already known-corrupted (per
                # `_log_has_corrupted_entry`'s own documented reasoning:
                # "once any corrupted entry is found anywhere in the log,
                # the entire history is treated as untrustworthy") and a
                # DELETE that silently discards it anyway. write_page(),
                # get_history(), get_version(), and diff_versions() all
                # refuse to trust a corrupted HEAD regardless of whether
                # the caller sent any precondition header -- delete_page()
                # was the one method where this guard was reachable ONLY
                # via If-Match, even though a bare `DELETE` with no
                # If-Match (there's no natural If-Match value to send for
                # "just delete this page", unlike an edit) is the
                # ordinary, most common way this app's own API exposes
                # deletion. An editor -- or, since this is a POC with no
                # real auth per GPC-188, anyone with ordinary write access
                # -- could trigger SimpleRCS's known HEAD-detection
                # corruption via an otherwise-ordinary rejected PUT, and
                # then remove all trace of it with a plain DELETE that
                # returned a clean success, leaving an unreadable
                # corrupted entry under a tombstone forever.
                # Initialized before the branch, not inside it: the capture
                # branch further down needs "does this history have a HEAD
                # to compare the live file against" for a page whose
                # `.srcs` did NOT exist on entry too -- a case where this
                # block never runs at all and the name would otherwise be
                # unbound.
                existing: list[dict] = []
                if history_existed:
                    existing = rcs.log(limit=1)
                    if existing and not (existing[0].get("author") or existing[0].get("date")):
                        logger.error(
                            "delete_page: HEAD entry for %r looks corrupted (blank author "
                            "and date) -- likely SimpleRCS's HEAD-detection false-positive "
                            "bug, refusing to trust it as the current version",
                            rel_path,
                        )
                        raise StorageCorruptionError(
                            rel_path,
                            "the page's current history entry appears corrupted and cannot "
                            "be safely deleted -- contact an administrator if this persists",
                        )
                    # `("" if page_exists_live else None)`, not a bare
                    # `None`, when `existing` comes back empty -- found
                    # auditing this in round 39, same root cause as
                    # write_page()'s identical fix (see that method's own
                    # extensive comment on this exact distinction).
                    # `history_existed` only means "a `.srcs` FILE exists
                    # on disk", not "it has any commits" -- a `.srcs` file
                    # can genuinely exist with a valid header but zero
                    # commits (SimpleRCS's own constructor produces this
                    # as a side effect of merely opening a not-yet-existing
                    # path; see `_remove_stray_zero_commit_history_file`'s
                    # docstring for how that normally gets cleaned up, and
                    # for why it can still survive as a documented
                    # residual risk). The OLD `else None` here meant a
                    # live page in exactly that state reported
                    # `current_version=None` -- not `""`, what
                    # read_page()/GET actually report -- so a client
                    # faithfully echoing the page's own real ETag
                    # (`If-Match: ""`) was wrongly rejected with 412,
                    # since `_if_match_satisfied` unconditionally returns
                    # False whenever `current_version` is `None`.
                    current_version = existing[0]["ver"] if existing else ("" if page_exists_live else None)
                elif page_exists_live:
                    current_version = ""
                else:
                    current_version = None

                if if_match is not None:
                    # RFC 7232 If-Match support for DELETE -- found
                    # auditing this in round 19: write_page() has an
                    # elaborate, spec-compliant If-Match/If-None-Match
                    # implementation specifically so a client can refuse
                    # to write over a version it hasn't seen, but
                    # delete_page() accepted no precondition at all --
                    # ANY DELETE unconditionally removed the current live
                    # page regardless of what version the caller actually
                    # intended to delete, with no way to say "only delete
                    # if the page is still at version X". A second editor
                    # who saved a change the deleting client never saw had
                    # their edit silently discarded by the delete, with
                    # zero protection.
                    #
                    # `current_version if page_exists_live else None`, not
                    # bare `current_version`, for the SATISFACTION check --
                    # the exact same substitution write_page()'s own
                    # identical If-Match check makes (see that method's
                    # own extensive comment on this line, added for round
                    # 10): a soft-deleted page (live .md file gone, but
                    # delete_page()'s own tombstone commit means
                    # `current_version` above is non-None -- the tombstone's
                    # real version) must NOT satisfy any If-Match value,
                    # including "*", since RFC 7232 §3.1's "*" means "the
                    # resource currently has ANY representation", which is
                    # exactly false for one with no live file. Before this
                    # fix (found auditing this in round 21), delete_page()
                    # didn't reach this If-Match block AT ALL for a
                    # currently-missing page (an unconditional
                    # `PageNotFoundError` at the very top of this method
                    # fired first, before if_match was ever examined) --
                    # this substitution mirrors write_page()'s already-
                    # correct handling of the identical resource states,
                    # now that delete_page() reaches this check for them
                    # too. The *reported* `current_version` in the
                    # exception below stays the real peeked value either
                    # way (useful diagnostic info for the soft-deleted
                    # case specifically) -- only the satisfaction check
                    # itself needs the live-existence gate.
                    if not _if_match_satisfied(if_match, current_version if page_exists_live else None):
                        # `_remove_stray_zero_commit_history_file()`, guarded
                        # on `not history_existed` -- found auditing this in
                        # round 35. `SimpleRCS(str(history_path))` above
                        # already physically created a real, zero-commit
                        # `.srcs` file the moment it was constructed, IF
                        # history didn't already exist -- see that method's
                        # own docstring for why this is a documented
                        # SimpleRCS side effect, not something this class
                        # opted into. The seed-read error branches further
                        # below already undo this exact side effect before
                        # re-raising; this 412 path (and the 404 one right
                        # after it) never got the same treatment, so a
                        # rejected DELETE against a page that never had real
                        # history left a permanent stray file behind --
                        # `_safe_exists(history_path, ...)` reports `True`
                        # for it forever after, so `GET .../history` returns
                        # a normal `200 []` for a page `GET /pages/{path}`
                        # still (correctly) 404s on. Only when `not
                        # history_existed` -- if history genuinely already
                        # existed before this call, there's a REAL file here
                        # that must never be touched.
                        if not history_existed:
                            self._remove_stray_zero_commit_history_file(rcs, history_path, rel_path)
                        raise PageConflictError(
                            rel_path,
                            expected_version=_normalized_expected_version(if_match),
                            current_version=current_version,
                        )
                # A history whose live file is gone with nothing in the log
                # to explain where it went -- exactly what
                # `external_changes()` reports, tested with the same
                # `_is_tombstone_log()` predicate it uses in its own pass 2
                # (round 56). This is the SECOND success shape of this
                # method: there is no file to unlink, so all that happens
                # is the tombstone commit, and the point of allowing it is
                # that until now nothing could record one.
                #
                # Measured before this branch existed: a page removed in
                # Obsidian or Finder was reported by `GET /external-changes`
                # with `verdict: "deleted"` and the standing instruction to
                # run `DELETE /pages/{path}`, and that DELETE raised
                # `PageNotFoundError` -- a 404 -- because of the check just
                # below. So did `move_page()` for the `renamed` verdict; the
                # recreate-then-move workaround was refused by
                # `DestinationExistsError` once reconcile had captured the
                # destination. The report named a fix and every spelling of
                # it was a dead end, on a deployment whose only rename and
                # delete surface for a human IS Obsidian (`routers/views.py`
                # is GET-only). The report also DEGRADES: one further edit
                # to the renamed file breaks the byte-identity match and
                # flips the verdict from `renamed` to `deleted`, so the
                # entry that could not be cleared was also the entry most
                # likely to be wrong.
                #
                # This does NOT make the verdict automatic, and that
                # distinction is the whole design (SPEC section 9.7): the
                # same detection runs unattended behind
                # `tools/vault-snapshot`'s 15-minute timer, where a wrong
                # verdict applied on its own would be committed and
                # snapshotted before anyone saw it. Nothing here acts on a
                # verdict. A person who has read `reason` calls this, and
                # this stops answering 404 to them.
                #
                # `bool(existing)` is load-bearing, not defensive: a `.srcs`
                # with a valid header and zero commits is a real state (see
                # `_remove_stray_zero_commit_history_file`'s docstring), and
                # there is nothing to tombstone on top of -- that case keeps
                # its 404 and its round-35 cleanup. `_is_tombstone_log`
                # rather than a `[deleted]` check for the same reason
                # `external_changes()` uses it: a page that left through the
                # front door already said so, and stamping a second
                # tombstone on top of a `[moved to <dest>]` one would erase
                # the signpost telling anyone arriving from an old link
                # where the page went.
                orphaned_history = (
                    history_existed and bool(existing) and not _is_tombstone_log(existing[0].get("log") or "")
                )
                # Deferred from the top of this method (see this method's
                # own comment there on why) -- reached only once If-Match
                # (if any was given) is already known to be satisfied, so
                # a page that's genuinely never existed still correctly
                # 404s here rather than proceeding into the seed/tombstone
                # logic below, which assumes a live file actually exists.
                if not page_exists_live and not orphaned_history:
                    # Same stray-file cleanup, and same reasoning, as the
                    # 412 branch just above (round 35) -- a bare `DELETE`
                    # with no If-Match against a page that never existed
                    # reaches this exact 404 instead, and needs the
                    # identical guard.
                    if not history_existed:
                        self._remove_stray_zero_commit_history_file(rcs, history_path, rel_path)
                    raise PageNotFoundError(rel_path)
                # Same shared capture rule `write_page()` uses -- see
                # `_capture_out_of_band_content()`. The stakes are strictly
                # higher on this path: a few lines below, this method
                # UNLINKS the live file, so an out-of-band edit history
                # never captured is not merely misattributed, it is the
                # only copy and it is about to be destroyed.
                #
                # `None` on the orphaned-history path, where there is no
                # live file to capture: capture's whole job is to preserve
                # an out-of-band edit before the unlink destroys it, and on
                # that path there is neither a file to read nor an unlink to
                # protect it from. Everything downstream that dereferences
                # `capture.witness` sits below the `return` a few lines on,
                # which is what keeps this `None` from reaching any of it.
                #
                # This conditional is a STATEMENT, not a guard, and the
                # difference is worth knowing before anyone goes looking for
                # the test that pins it: there isn't one, because there is
                # nothing to pin. `_capture_out_of_band_content()` already
                # answers `_CaptureOutcome("clean", _NO_LIVE_FILE)` for a
                # missing file at its very first line, so calling it here
                # unconditionally is byte-identical in behaviour (measured:
                # the whole suite stays green with this `if` removed). What
                # earns the `None` is that it makes the skip legible and
                # turns a later mistake loud -- the `return` below is the
                # load-bearing half, and THAT one has revert guards.
                capture = (
                    None
                    if not page_exists_live
                    else self._capture_out_of_band_content(
                        rcs,
                        rel_path=rel_path,
                        page_path=page_path,
                        history_path=history_path,
                        existing=existing,
                        history_exists=history_existed,
                        page_exists_live=page_exists_live,
                        caller="delete_page",
                        corruption_detail=(
                            "the page's content appears to trigger a storage engine bug and "
                            "could not be safely preserved -- this page was NOT deleted; "
                            "contact an administrator if this persists"
                        ),
                    )
                )
                # Re-checked here, immediately before the actual mutating
                # tombstone commit -- same reasoning as this method's own
                # unlink-time recheck a few lines below (round 24),
                # applied to `history_path` instead of `page_path` (round
                # 27): the mkdir/SimpleRCS-open/`rcs.log()`/If-Match
                # precondition work above is real I/O, not instantaneous,
                # so a hard link created by something OUTSIDE this class's
                # API during that window would otherwise be invisible to
                # the earlier check.
                #
                # Called UNCONDITIONALLY, not gated on the stale entry-
                # time `history_existed` flag -- found auditing this in
                # round 31, mirroring write_page()'s own identical fix
                # (see that method's own extensive comment for the full
                # reasoning): the seed-commit branch above (when
                # `history_existed` was False at entry) durably creates
                # and writes real content to `history_path` via a genuine
                # `rcs.commit(live_content, ...)` call -- real I/O an
                # external hard-link race could land during, exactly the
                # window this recheck exists to close. The previous
                # `if history_existed:` gate assumed that branch couldn't
                # have created anything worth rechecking, which is false;
                # `_refuse_if_hard_linked()` already no-ops safely on a
                # genuinely-nonexistent path, so calling it
                # unconditionally is always safe.
                self._refuse_if_hard_linked(history_path, rel_path, what="history (.srcs) file")
                # The orphaned-history path's own last-moment witness --
                # round 56, and the exact counterpart of the
                # `_live_file_unchanged()` check below, which this path
                # never reaches (it returns before the unlink). There the
                # danger is an external save landing in a file this method
                # is about to remove; here it is an external save landing in
                # a path this method is about to declare empty. The window
                # is the same real I/O -- the SimpleRCS open, `rcs.log()`,
                # the If-Match evaluation and the hard-link recheck -- and
                # the file coming back is not hypothetical: it is what
                # Obsidian's undo does, and what a sync client does when the
                # delete it replicated is reverted upstream. Committing
                # `[deleted]` over it would leave a page that answers `GET`
                # while its history says it is gone, with the report that
                # sent the caller here now silent about it.
                #
                # Refusing rather than falling through to the live-file
                # branch, even though the file is now there: this call
                # already evaluated If-Match against "no representation
                # exists" and already skipped the capture, so proceeding
                # would delete a file nobody read under a precondition
                # nobody could have stated.
                if not page_exists_live and self._safe_exists(page_path, rel_path):
                    raise LiveFileChangedError(
                        rel_path,
                        "this page's file reappeared while its deletion was being recorded -- nothing "
                        "was changed; re-read the page (read_page, or GET /pages/<path>) and retry",
                    )
                rcs.commit("", author=author, log="[deleted]")
                # Post-commit corruption check -- found auditing this in
                # round 33. write_page()'s own equivalent defense (see
                # that method's extensive comment on `if content.strip()
                # and not stored_content.strip():`) against SimpleRCS's
                # HEAD-detection false-positive bug is gated on the NEW
                # content being non-blank, because it can only notice the
                # bug by seeing real input come back empty. That gate
                # doesn't apply here at all -- this commit's content is
                # UNCONDITIONALLY "" (a tombstone always is), so there's
                # no content round-trip to compare -- but the same
                # underlying SimpleRCS bug can still be triggered by the
                # `author` field (also written into the raw .srcs block,
                # through the identical `codec.escape()` call content
                # itself goes through), corrupting the tombstone's own
                # metadata while leaving nothing else here able to
                # notice: `author` is a completely ordinary, realistic
                # display name here (e.g. "whoever @admin" -- this exact
                # phrase is already this codebase's own established
                # non-adversarial trigger example, see
                # tests/test_local_storage.py's existing corruption
                # tests), reachable through totally ordinary DELETE
                # usage, no path traversal or control characters
                # involved. Checked the same way get_version() already
                # checks a HISTORICAL entry for this exact signature at
                # read time (local.py, `get_version`): a real commit
                # ALWAYS has a non-blank author and date, so both coming
                # back blank is SimpleRCS's own documented corrupted-
                # parse shape, not something a legitimate delete could
                # ever produce. Left unchecked, this DELETE (204, looks
                # completely successful) permanently bricks the page's
                # history -- get_history()/get_version()/diff_versions()
                # 500 on it forever, and any future write_page() to the
                # same path is refused by the existing round-19
                # corrupted-HEAD-peek defense, with no in-API recovery.
                tombstone_meta = rcs.log(limit=1)[0]
                tombstone_version = tombstone_meta.get("ver") or ""
                if not (tombstone_meta.get("author") or tombstone_meta.get("date")):
                    logger.error(
                        "delete_page: tombstone commit for %r looks corrupted (blank author and "
                        "date) -- likely SimpleRCS's HEAD-detection false-positive bug triggered "
                        "by the author field",
                        rel_path,
                    )
                    raise StorageCorruptionError(
                        rel_path,
                        "the delete appears to have been silently corrupted by the underlying "
                        "storage engine (the tombstone's metadata came back blank) -- please "
                        "retry, ideally with a different X-Wiki-Author value",
                    )
            except SimpleRCSCorruptionError as exc:
                # Same reasoning as write_page/get_history/get_version/
                # diff_versions' own handling -- found auditing this in
                # round 7: this was the one write path missed when that
                # fix was applied everywhere else, so a corrupted .srcs
                # file turned DELETE into an unmapped 500 instead of
                # this API's usual {"detail": ...} shape.
                logger.error("delete_page: SimpleRCS reported corrupted history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc
            except OSError as exc:
                # Same reasoning as write_page()'s identical guard (see
                # that call's own extensive comment) -- SimpleRCS's own
                # commit() can raise a bare OSError (disk-full, a
                # transient I/O error on a synced/network mount) that
                # nothing here used to catch (found auditing this in
                # round 17).
                logger.error("delete_page: OS error writing history for %r: %s", rel_path, exc)
                raise StorageAccessError(rel_path) from exc
            finally:
                self._close_in_finally(rcs, rel_path)

            # The orphaned-history path ends here -- round 56. The tombstone
            # is committed and durable, which is the entire operation when
            # there was no live file to begin with: everything below reads
            # `capture.witness` (`None` on this path) and unlinks
            # `page_path`, and neither has a meaning here.
            #
            # Skipping `_remove_empty_ancestor_directories()` is deliberate
            # too, not just a consequence of returning early. That cleanup
            # exists to tidy up after THIS method emptied a directory
            # (round 35); on this path nothing was removed, so there is
            # nothing of ours to tidy, and the directory -- if it is even
            # still there -- is holding whatever else the person who deleted
            # the file outside the wiki left in it. Measured: without this
            # return, deleting the last page in `notes/` outside the wiki
            # and then clearing the report removes `notes/` as well, which
            # is a directory this method never touched.
            #
            # It also keeps the tail away from the case where a DIRECTORY
            # now occupies the page's path (`_safe_exists()` is false for
            # one, so it reaches here). The thing that goes wrong there is
            # NOT the `unlink()` -- a first draft of this comment said it
            # was, and the measurement says otherwise. It is
            # `_refuse_if_hard_linked(page_path, ...)` two lines further
            # down: every directory has `st_nlink >= 2` (its own `.` plus
            # its parent's entry), so that check fires and reports "this
            # page's live file is hard-linked from another location on
            # disk" -- a sentence with no relationship to what happened --
            # as a 500, AFTER the tombstone is already committed and
            # durable. The caller is told the delete failed when it
            # succeeded.
            #
            # A BROKEN SYMLINK at the page path was in that list too, and
            # does not belong: `_normalize_rel_path()` raises
            # `InvalidPagePathError` for a dangling link anywhere on the
            # path, and it runs at the very top of this method, so that
            # state never reaches this line at all (measured -- identical
            # with and without this return).
            if capture is None:  # i.e. not `page_exists_live`
                return

            # The tombstone commit above is already durable (SimpleRCS's
            # stream is flushed by _close() in the `finally` just above) --
            # this unlink() runs strictly after it, so an OSError here (the
            # containing directory losing write/execute permission between
            # the initial page_exists check and this call, or an external
            # sync tool removing it concurrently -- the same class of
            # scenario this module's own docstring already treats as real,
            # not contrived) can't roll the commit back. Left unguarded,
            # such an OSError used to propagate straight past this class as
            # a raw, unmapped exception -- this app has no generic
            # OSError/Exception handler (moziwiki/errors.py only maps typed
            # storage exceptions), so it fell through to a bare Starlette
            # 500, breaking the {"detail": ...} shape every other failure
            # in this API guarantees -- while leaving history already
            # recording a "[deleted]" tombstone even though the live file
            # was never actually removed (found auditing this in round 12).
            # Every other filesystem touchpoint in this class already
            # degrades to a clean, typed error the same way (see
            # write_page's own OSError branches on the identical
            # "committed to history, but the live file operation failed"
            # shape) -- this call was the one left unguarded.
            # Re-checked immediately before the actual unlink, not just the
            # once at the top of this method -- same fix and reasoning as
            # write_page()'s own identical re-check (found auditing this
            # in round 24): the tombstone commit above is real file I/O,
            # not instantaneous, so a hard link created by something
            # OUTSIDE this class's API during that window was invisible to
            # the earlier check. If the file's meanwhile been removed
            # entirely (externally, or is otherwise inaccessible),
            # `_refuse_if_hard_linked()`'s own `stat()` failure is
            # swallowed (see its docstring) and the `unlink()` below
            # surfaces that same condition through its own, already-
            # established OSError handling instead.
            self._refuse_if_hard_linked(page_path, rel_path)
            # Immediately before the unlink, beside the hard-link re-check
            # and for exactly the same reason -- round 51. `capture.witness`
            # is the identity of the file `_capture_out_of_band_content()`
            # read near the top of this method; everything since (the
            # capture's own `checkout()`/`commit()`, the hard-link re-check,
            # the tombstone commit and its corruption check, `_close()`) is
            # real I/O, and an external atomic save landing in it was
            # captured by nothing and then deleted outright by the unlink
            # below. The stakes here are the ones SPEC 4.5 names as the
            # pre-capture problem in so many words -- an uncaptured edit
            # "유일한 사본인 채로 삭제", deleted while it is the only copy.
            # The shapes this check does and does not see are measured in
            # `_LiveFileWitness`'s own docstring, on the delete half as well
            # as the write half: with round 51's `stat()` witness an in-place
            # same-length external save was destroyed in 23 to 50 of 50
            # trials on ext4; with round 52's content witness, 0 of 50.
            #
            # Refusing beats proceeding even though the tombstone above is
            # already committed and cannot be rolled back (SimpleRCS has no
            # undo -- the same limitation every sibling branch here
            # documents): a page whose history says "[deleted]" while its
            # file is still on disk is a state this class already handles
            # (the next `write_page()`/`reconcile()` captures that file),
            # whereas an unlink here destroys the only copy of somebody's
            # edit permanently.
            if not _live_file_unchanged(page_path, capture.witness):
                logger.error(
                    "delete_page: the live file for %r was replaced by something outside this API "
                    "after its content was captured and before this delete's unlink -- refusing to "
                    "remove it so that out-of-band edit survives on disk; a '[deleted]' tombstone "
                    "was already committed to history, so .srcs and .md are now out of sync for "
                    "this page",
                    rel_path,
                )
                # Same correction as `_atomic_write()`'s twin -- round 52.
                # "the file was NOT removed" is true, and on its own it is
                # also misleading: the `[deleted]` tombstone above is already
                # durable (the log line beside it says so), so the page reads
                # as deleted in its history while its file is still there.
                # And the remedy has to name a surface an agent has --
                # `mcp_server._as_tool_error()` hands this text straight to a
                # model, which has `read_page`, not a page to reload.
                raise LiveFileChangedError(
                    rel_path,
                    "another program saved this page while it was being deleted -- the file was "
                    "NOT removed, so that change is still on disk"
                    + (
                        f", but a '[deleted]' tombstone was already recorded in its history as "
                        f"version {tombstone_version}"
                        if tombstone_version
                        else ""
                    )
                    + "; re-read the page (read_page, or GET /pages/<path>) and retry the delete if "
                    "you still want it gone",
                )
            try:
                page_path.unlink()
            except FileNotFoundError:
                # Round 51. Reaching here means something outside this API
                # removed the file after this method's own entry-time
                # existence check (which already 404s a page that was never
                # there) -- `rsync --delete`, a page dropped in Finder or
                # Obsidian. The caller asked for the file to be gone and it
                # is gone; the tombstone above records the delete. Raising
                # instead -- which is what the generic branch below did --
                # answered an ordinary race with a 400 for a DELETE that had
                # in every observable sense succeeded.
                logger.info(
                    "delete_page: the live file for %r had already been removed by something else "
                    "by the time this delete unlinked it -- the '[deleted]' tombstone is committed "
                    "and the page is gone, which is what was asked for",
                    rel_path,
                )
            except OSError as exc:
                logger.error(
                    "delete_page: committed a '[deleted]' tombstone to history for %r but failed to "
                    "remove the live page file (%s) -- .srcs and .md are now out of sync for this page",
                    rel_path,
                    exc,
                )
                raise InvalidPagePathError(rel_path, "filesystem rejected this path (see server logs)") from exc
            # Best-effort: removes `page_path.parent` and any further-up
            # ancestor directories that are now empty, stopping at the
            # first non-empty one or at `root` -- see this helper's own
            # docstring for the full reasoning (round 35).
            self._remove_empty_ancestor_directories(page_path.parent)

    def get_history(  # noqa: C901 -- round-34 whole-chain corruption check (before `limit` is applied) added a branch
        self,
        path: str,
        limit: int | None = None,
    ) -> list[HistoryEntry]:
        rel_path = self._normalize_rel_path(path)
        history_path = self._history_fs_path(rel_path)

        with self._lock_for(rel_path):
            if not self._safe_exists(history_path, rel_path):
                # A page whose LIVE .md file exists but has no .srcs
                # history yet is a real, first-class state elsewhere in
                # this class -- this module's own docstring treats files
                # "placed directly under WIKI_ROOT... synced via Dropbox/
                # JuiceFS" as normal, write_page()'s own precondition logic
                # computes `current_version = ""` for exactly this case,
                # and read_page()/GET /pages/{path} correctly return 200
                # for it. Before this fix, this was the one sibling method
                # that never checked the LIVE file at all, unconditionally
                # 404ing "page not found" here whenever history was
                # missing -- a genuine cross-endpoint inconsistency (found
                # auditing this in round 20): GET /pages/{path} says a page
                # exists (200) while GET /pages/{path}/history says it
                # doesn't (404), for the exact same path, at the exact
                # same moment, even though the page is simultaneously
                # listed in GET /pages. "Page exists but has no commit
                # history yet" is correctly modeled as an EMPTY history,
                # not a missing page.
                if self._safe_exists(self._page_fs_path(rel_path), rel_path):
                    return []
                raise PageNotFoundError(rel_path)

            # `rcs = None` here, and the constructor call moved INSIDE the
            # try block below (it used to sit here, before the try) --
            # found auditing this in round 20: the constructor itself does
            # real file I/O (`open(...)` inside simple_rcs's own
            # `__init__`) and can raise a bare, unmapped OSError --
            # `_safe_exists()` just above is a stat-only check (needs only
            # directory search permission, which can succeed even when the
            # file's own read permission is denied), and a TOCTOU removal
            # between that check and this open is an equally real trigger.
            # The `except OSError` branch a few lines down already exists
            # for I/O errors from `rcs.log()` itself -- it just never
            # covered the constructor's own I/O until now. `rcs = None`
            # lets `finally` tell "construction itself failed, nothing to
            # close" apart from "construction succeeded" without a second
            # nested try.
            rcs = None
            try:
                rcs = self._open_history(history_path)
                # Always the FULL, unlimited log here -- `limit` is applied
                # by slicing `entries` further down, AFTER the corruption
                # checks below have already run over the whole chain --
                # found auditing this in round 34. `rcs.log(limit=N)`
                # walks the reverse-delta chain newest-first and stops
                # EARLY once it has collected N entries (see SimpleRCS's
                # own `log()`), so a caller-supplied `limit` used to mean
                # this method's corruption checks below only ever saw the
                # N most recent entries too -- any corruption OLDER than
                # that window was never even read into `entries` to begin
                # with, let alone checked. `get_version()`/
                # `diff_versions()` deliberately always call `rcs.log()`
                # with no limit specifically so a corrupted entry ANYWHERE
                # in the chain is caught regardless of which version was
                # actually requested (see `_log_has_corrupted_entry`'s own
                # docstring: "once any corrupted entry is found anywhere
                # in the log, the entire history is treated as
                # untrustworthy") -- this method's own inline checks never
                # got the same "whole chain is the unit of trust" treatment
                # for its OWN `limit` parameter, so
                # `GET /pages/{path}/history?limit=N` (the client-supplied
                # `limit` flows straight through from routers/pages.py)
                # could return a normal 200 with an apparently-clean
                # partial history for a page every OTHER read on (GET
                # /pages/{path}, .../versions/{v}, .../diff, and even
                # .../history with NO limit) already correctly 500s
                # StorageCorruptionError for, purely because the caller
                # happened to ask for fewer entries than where the
                # corruption sits in the chain.
                entries = rcs.log()
                # Defense against the same SimpleRCS HEAD-detection false-
                # positive bug write_page()'s/delete_page()'s own commits
                # are checked for, and that get_version()/diff_versions()
                # already detect at READ time via the identical two
                # signals -- get_history() was the one sibling method that
                # never got this treatment (found auditing this in
                # round 18): it used to blindly map every rcs.log() entry
                # straight into a HistoryEntry, serving fabricated/
                # duplicate rows with a normal 200 -- e.g. for a page
                # GET /pages/{path} itself reports 404 for (a poisoned
                # PageWriteRequest.message can trigger this on a write
                # that write_page() otherwise correctly REJECTS: the
                # corrupted .srcs block is already durably written by the
                # time write_page()'s own content round-trip check runs
                # and aborts the request -- SimpleRCS exposes no "undo
                # last commit" operation, so the corrupted row survives in
                # history regardless of the write's own outcome).
                seen_versions: set[str] = set()
                for e in entries:
                    ver = e.get("ver") or ""
                    if ver and ver in seen_versions:
                        logger.error(
                            "get_history: version %r of %r is ambiguous -- more than one "
                            "history entry shares this version number, likely SimpleRCS's "
                            "HEAD-detection false-positive bug",
                            ver,
                            rel_path,
                        )
                        raise StorageCorruptionError(
                            rel_path,
                            f"version {ver!r} is ambiguous (multiple history entries share "
                            "this version number) -- history cannot be safely listed",
                        )
                    seen_versions.add(ver)
                    if not (e.get("author") or e.get("date")):
                        logger.error(
                            "get_history: an entry of %r looks corrupted (blank author and "
                            "date) -- likely SimpleRCS's HEAD-detection false-positive bug",
                            rel_path,
                        )
                        raise StorageCorruptionError(
                            rel_path,
                            "a history entry appears corrupted and cannot be safely listed",
                        )
            except SimpleRCSCorruptionError as exc:
                logger.error("get_history: SimpleRCS reported corrupted history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc
            except ValueError as exc:
                # SimpleRCS's own constructor does real v2-header parsing
                # and raises a bare ValueError (not SimpleRCSCorruptionError)
                # for a malformed header it can't make sense of -- e.g. an
                # unrecognized `hash_algo=` value (found auditing this in
                # round 23; same underlying SimpleRCS behavior write_page()/
                # delete_page()'s own identical round-23 fixes cover, and
                # that get_version()/diff_versions() already caught
                # incidentally via their round-21 `except (KeyError,
                # ValueError)` guard -- this was the one remaining sibling
                # read method never given the equivalent treatment).
                logger.error("get_history: SimpleRCS raised ValueError reading history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc
            except OSError as exc:
                # Same reasoning as write_page()'s identical guard (see
                # that call's own extensive comment) -- found auditing
                # this in round 17.
                logger.error("get_history: OS error reading history for %r: %s", rel_path, exc)
                raise StorageAccessError(rel_path) from exc
            finally:
                if rcs is not None:
                    self._close_in_finally(rcs, rel_path)

        # `limit` applied HERE -- a plain slice of the already-fully-
        # validated, newest-first `entries` list (see the comment above
        # `rcs.log()` for why the corruption checks couldn't run on this
        # already-truncated view instead). Equivalent to what
        # `rcs.log(limit=limit)` itself would have returned FOR limit >= 1,
        # and deliberately not equivalent below that (found auditing this in
        # round 47, which is also why this no longer claims to be):
        # SimpleRCS truncates with `if limit and len(history) >= limit:
        # break`, so `rcs.log(0)` returns the WHOLE log (0 is falsy) where
        # this returns nothing, and `rcs.log(-1)` returns one entry where
        # this drops the OLDEST. `routers/pages.py` rejects both with a 422
        # (`Query(ge=1)`), so neither reaches this over HTTP -- but the
        # `WikiStorage.get_history()` interface itself narrows `limit`
        # nowhere, so an in-process caller can still pass them and must not
        # be told they mean what SimpleRCS would have made of them.
        if limit is not None:
            entries = entries[:limit]
        return [
            HistoryEntry(
                # `or`, not the dict's own default arg -- see read_page's
                # comment on why.
                version=e.get("ver") or "",
                author=e.get("author") or "",
                date=e.get("date") or "",
                message=e.get("log") or "",
            )
            for e in entries
        ]

    def get_version(self, path: str, version: str) -> PageContent:  # noqa: C901 -- round-21 KeyError/ValueError guard added a branch
        rel_path = self._normalize_rel_path(path)
        history_path = self._history_fs_path(rel_path)

        with self._lock_for(rel_path):
            if not self._safe_exists(history_path, rel_path):
                raise PageNotFoundError(rel_path)

            # `rcs = None` + constructor moved inside the try below -- same
            # fix and reasoning as get_history()'s identical one (found
            # auditing this in round 20): the constructor itself does real
            # file I/O and can raise a bare, unmapped OSError that used to
            # sit outside this method's existing `except OSError` branch.
            rcs = None
            try:
                rcs = self._open_history(history_path)
                entries = rcs.log()
                if _log_has_corrupted_entry(entries):
                    # Whole-chain check -- see _log_has_corrupted_entry's
                    # docstring for why a corrupted entry ANYWHERE in the
                    # log (not just the specific version requested below)
                    # already makes checkout() of every version suspect
                    # (found auditing this in round 19).
                    logger.error(
                        "get_version: history for %r contains a corrupted entry -- refusing to "
                        "read any version until it's resolved, likely SimpleRCS's HEAD-detection "
                        "false-positive bug",
                        rel_path,
                    )
                    raise StorageCorruptionError(
                        rel_path,
                        "this page's history contains a corrupted entry and cannot be safely "
                        "read until it's resolved -- contact an administrator if this persists",
                    )
                entries_by_version = {e["ver"]: e for e in entries}
                if version not in entries_by_version:
                    raise VersionNotFoundError(rel_path, version)
                if sum(1 for e in entries if e["ver"] == version) > 1:
                    # The PRIMARY, directly-demonstrated corruption
                    # signature (found auditing this in round 16, more
                    # reliable than the blank-content-and-metadata check
                    # below): SimpleRCS's HEAD-detection false-positive
                    # bug can confuse its own version-increment logic into
                    # generating the SAME "ver" string for two genuinely
                    # different history entries. `entries_by_version`
                    # above is a plain dict comprehension -- Python's dict
                    # literal semantics silently keep only the LAST entry
                    # seen for a duplicate key, discarding the other one
                    # entirely -- so `entries_by_version[version]` can
                    # resolve to a completely different real commit than
                    # the one the caller actually asked for by that
                    # version number, with both the metadata (author/
                    # date/message) AND the checked-out content coming
                    # from that wrong, silently-substituted entry instead.
                    # There is no way to disambiguate which of the
                    # colliding entries the caller meant, so this refuses
                    # both rather than guessing.
                    logger.error(
                        "get_version: version %r of %r is ambiguous -- more than one history "
                        "entry shares this version number, likely SimpleRCS's HEAD-detection "
                        "false-positive bug",
                        version,
                        rel_path,
                    )
                    raise StorageCorruptionError(
                        rel_path,
                        f"version {version!r} is ambiguous (multiple history entries share this "
                        "version number) and cannot be safely read",
                    )
                # A `\r` in the STORED history means this `.srcs` predates
                # round 47's `_without_cr()` fold, and every version in it
                # is untrustworthy -- see `_without_cr`'s own docstring for
                # the measured failure and
                # `_history_predates_the_carriage_return_fold`'s for why
                # the question has to be asked of the file rather than of
                # `checkout()`'s answer (round 47 asked the reconstruction,
                # which is exactly what destroys the `\r`, so the guard
                # refused HEAD -- the one version SimpleRCS reconstructs
                # correctly -- and passed every wrong one). Nothing can
                # recover the right bytes from such a chain: the
                # information is not in the file. What this DOES do is
                # stop the silent part -- a 200 carrying another version's
                # content -- and say so, which is the same trade every
                # other corruption guard in this method makes. Asked
                # BEFORE the checkout, so a contaminated chain is never
                # walked: the bound goes in front of the work. It cannot
                # fire on history written since the fold, because no
                # committed content contains a `\r` any more.
                if self._history_is_unreadable(history_path, entries):
                    logger.error(
                        "get_version: history for %r contains carriage returns -- refusing to read "
                        "any version, its delta chain cannot be reconstructed correctly",
                        rel_path,
                    )
                    raise StorageCorruptionError(
                        rel_path,
                        f"version {version} comes from a history containing carriage returns, "
                        "which this page's delta chain cannot reconstruct correctly",
                    )
                content = rcs.checkout(version)
                if isinstance(content, bytes):
                    content = content.decode("utf-8", errors="replace")
                meta = entries_by_version[version]
                if not content.strip() and not (meta.get("author") or meta.get("date")):
                    # Defense against the same SimpleRCS HEAD-detection
                    # false-positive bug write_page()'s own commits are
                    # already checked for (see that function's extensive
                    # comment) -- applied here at READ time, to a
                    # historical entry this call didn't just write. A
                    # .srcs file can reach this corrupted state several
                    # ways this class doesn't fully control: written by a
                    # version of write_page() from before round 15 added
                    # its own defensive checks, restored from a backup, or
                    # migrated in from elsewhere -- this module's own
                    # docstring already treats externally-placed files
                    # under WIKI_ROOT as a first-class, supported case.
                    # The unambiguous symptom: a real commit ALWAYS has a
                    # non-blank author (write_page/delete_page's `author`
                    # parameter is required, defaulting no lower than
                    # "anonymous" via dependencies.get_author) and date --
                    # both coming back blank together with empty content
                    # is SimpleRCS's own documented corrupted-parse shape,
                    # not a legitimate "someone saved an empty page" case
                    # (found auditing this in round 16: without this,
                    # get_version() served silently wrong historical
                    # content -- e.g. a version-number collision this
                    # exact corruption can itself cause meant a
                    # DIFFERENT version's real content got served under
                    # the requested version's number -- with a normal 200
                    # and no error at all).
                    logger.error(
                        "get_version: version %r of %r looks corrupted (blank content and "
                        "metadata) -- likely SimpleRCS's HEAD-detection false-positive bug",
                        version,
                        rel_path,
                    )
                    raise StorageCorruptionError(
                        rel_path,
                        f"version {version!r} appears corrupted and cannot be safely read",
                    )
            except SimpleRCSCorruptionError as exc:
                # SimpleRCS raises this itself for a genuinely corrupted
                # delta chain (bad base64/base85, a truncated BSDIFF patch,
                # a malformed RCS delta script) -- distinct from
                # write_page's own defensive check above (that one catches
                # a *silent* false-positive with no exception at all; this
                # one is SimpleRCS already telling us something's wrong).
                # Previously uncaught here, so it surfaced as a raw,
                # unmapped 500 instead of this API's usual {"detail": ...}
                # shape.
                logger.error("get_version: SimpleRCS reported corrupted history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc
            except (KeyError, ValueError) as exc:
                # SimpleRCS.checkout() itself can raise a bare KeyError
                # ('text') or ValueError ("...reached start of file")
                # instead of its own typed SimpleRCSCorruptionError above,
                # for a DIFFERENT corruption shape than either of this
                # method's own checks (duplicate-version / blank-metadata)
                # detect: a non-HEAD .srcs block whose ver/date/author/log
                # header parses cleanly (so it looks completely normal to
                # both of those checks -- and to _log_has_corrupted_entry's
                # whole-chain scan, and to get_history(), which never
                # touches content at all) but whose delta/text VALUE is
                # malformed (e.g. a missing closing unescaped '@' before
                # the next block's marker) -- SimpleRCS's own
                # `_parse_block_content_no_regex` silently omits the
                # `text` key in that case rather than raising there, and
                # its `commit()` method explicitly documents guarding this
                # exact scenario with `.get()`, but `checkout()`/`diff()`
                # don't apply the same guard walking the delta chain back
                # to reconstruct an older version. A realistic, not
                # contrived, trigger: this module's own docstring already
                # treats "restored from a backup", "migrated in from
                # elsewhere", and a crash mid-write (SimpleRCS's
                # stream.write()+truncate() isn't atomic) as first-class,
                # expected ways a .srcs file can reach an unexpected state
                # -- any of these can leave a block with a truncated delta
                # value while its header fields stay fully intact. Left
                # uncaught (found auditing this in round 21), this bypassed
                # the entire `{"detail": ...}` JSON contract every other
                # failure in this class goes through, surfacing instead as
                # Starlette's bare, unmapped `text/plain` 500.
                logger.error(
                    "get_version: SimpleRCS raised %s reconstructing %r of %r -- likely a malformed delta block",
                    type(exc).__name__,
                    version,
                    rel_path,
                )
                raise StorageCorruptionError(
                    rel_path,
                    f"version {version!r} appears corrupted and cannot be safely read",
                ) from exc
            except OSError as exc:
                # Same reasoning as write_page()'s identical guard (see
                # that call's own extensive comment) -- found auditing
                # this in round 17.
                logger.error("get_version: OS error reading history for %r: %s", rel_path, exc)
                raise StorageAccessError(rel_path) from exc
            finally:
                if rcs is not None:
                    self._close_in_finally(rcs, rel_path)

        return PageContent(
            path=rel_path,
            content=content,
            version=version,
            author=meta.get("author") or "",
            date=meta.get("date") or "",
            message=meta.get("log") or "",
        )

    def diff_versions(  # noqa: C901 -- round-21 KeyError/ValueError guard added a branch
        self, path: str, version_a: str, version_b: str
    ) -> Diff:
        rel_path = self._normalize_rel_path(path)
        history_path = self._history_fs_path(rel_path)

        with self._lock_for(rel_path):
            if not self._safe_exists(history_path, rel_path):
                raise PageNotFoundError(rel_path)

            # `rcs = None` + constructor moved inside the try below -- same
            # fix and reasoning as get_history()'s identical one (found
            # auditing this in round 20): the constructor itself does real
            # file I/O and can raise a bare, unmapped OSError that used to
            # sit outside this method's existing `except OSError` branch.
            rcs = None
            try:
                rcs = self._open_history(history_path)
                entries = rcs.log()
                if _log_has_corrupted_entry(entries):
                    # Whole-chain check -- same reasoning as get_version's
                    # identical one (see _log_has_corrupted_entry's
                    # docstring): rcs.diff() reconstructs both endpoints
                    # via the same reverse-delta chain rcs.checkout() uses,
                    # so a corrupted entry anywhere in the log can silently
                    # taint a diff between two OTHER, uncorrupted-looking
                    # versions too (found auditing this in round 19).
                    logger.error(
                        "diff_versions: history for %r contains a corrupted entry -- refusing to "
                        "diff any versions until it's resolved, likely SimpleRCS's HEAD-detection "
                        "false-positive bug",
                        rel_path,
                    )
                    raise StorageCorruptionError(
                        rel_path,
                        "this page's history contains a corrupted entry and cannot be safely "
                        "diffed until it's resolved -- contact an administrator if this persists",
                    )
                entries_by_version = {e["ver"]: e for e in entries}
                for version in (version_a, version_b):
                    if version not in entries_by_version:
                        raise VersionNotFoundError(rel_path, version)
                    if sum(1 for e in entries if e["ver"] == version) > 1:
                        # The PRIMARY, directly-demonstrated corruption
                        # signature -- same check and reasoning as
                        # get_version()'s own identical one (see that
                        # function's extensive comment): SimpleRCS's own
                        # version-increment logic can generate the SAME
                        # "ver" string for two genuinely different history
                        # entries, and the plain-dict `entries_by_version`
                        # comprehension above silently keeps only the LAST
                        # one seen for a duplicate key -- so diffing
                        # "version" here could silently diff against a
                        # completely different, wrongly-substituted entry
                        # than the one the caller actually asked for.
                        logger.error(
                            "diff_versions: version %r of %r is ambiguous -- more than one "
                            "history entry shares this version number, likely SimpleRCS's "
                            "HEAD-detection false-positive bug",
                            version,
                            rel_path,
                        )
                        raise StorageCorruptionError(
                            rel_path,
                            f"version {version!r} is ambiguous (multiple history entries share "
                            "this version number) and cannot be safely diffed",
                        )
                    meta = entries_by_version[version]
                    if not (meta.get("author") or meta.get("date")):
                        # Same defense as get_version()'s own identical
                        # check (see that function's extensive comment) --
                        # checked against METADATA alone here, not also
                        # requiring blank content the way get_version()
                        # can cheaply cross-check: diff_versions() never
                        # actually reads either version's own checked-out
                        # content directly (only rcs.diff()'s *result* is
                        # visible below), so there's no "checkout content"
                        # signal available to corroborate against at this
                        # point -- blank author+date alone is already the
                        # same unambiguous corrupted-entry signature (a
                        # real commit's `author` parameter is required,
                        # defaulting no lower than "anonymous"). Checked
                        # for BOTH version_a and version_b before ever
                        # calling rcs.diff(), since a corrupted entry on
                        # either side silently produces a diff against the
                        # wrong (or empty) content with no error at all
                        # (found auditing this in round 16).
                        logger.error(
                            "diff_versions: version %r of %r looks corrupted (blank metadata) "
                            "-- likely SimpleRCS's HEAD-detection false-positive bug",
                            version,
                            rel_path,
                        )
                        raise StorageCorruptionError(
                            rel_path,
                            f"version {version!r} appears corrupted and cannot be safely diffed",
                        )
                # Same carriage-return refusal as get_version()'s own
                # identical one above (see
                # `_history_predates_the_carriage_return_fold`), and
                # `_without_cr`'s docstring already named this method as
                # the second victim -- "`diff_versions()` builds a diff
                # neither committed version contains" -- while round 47
                # guarded only the sibling. Measured on a pre-fold chain
                # (1.0 `'a\rb\nc\n'`, 1.1 `'a\rB\nc\n'`), this returned a
                # 200 whose diff reports line 1 changing from `a` to `a\r`
                # and says nothing about `b` -> `B`, the only real
                # difference. `rcs.diff()` reconstructs both endpoints
                # through the same reverse-delta chain `checkout()` walks,
                # so the contamination is the same and so is the trade.
                if self._history_is_unreadable(history_path, entries):
                    logger.error(
                        "diff_versions: history for %r contains carriage returns -- refusing to "
                        "diff any versions, its delta chain cannot be reconstructed correctly",
                        rel_path,
                    )
                    raise StorageCorruptionError(
                        rel_path,
                        f"versions {version_a}/{version_b} come from a history containing carriage "
                        "returns, which this page's delta chain cannot reconstruct correctly",
                    )
                # `_fix_missing_hunk_header_newline()` -- see that
                # function's own docstring (round 34): `rcs.diff()`'s raw
                # output glues each hunk header directly onto its own
                # first body line with no separating newline, silently
                # merging them into one gray, uncolored row downstream.
                #
                # `Diff(path=rel_path, diff=...)`, not a bare `str` --
                # found auditing this in round 42, see `Diff`'s own
                # docstring (storage/base.py) for the full TOCTOU this
                # closes: `rel_path` was ALREADY computed and resolved
                # above (this method's very first line), under this SAME
                # lock acquisition -- surfacing it here, instead of
                # discarding it, lets a caller needing both the canonical
                # identity AND the diff text (routers/pages.py's
                # `diff_versions()` route) get everything from ONE call.
                return Diff(path=rel_path, diff=_fix_missing_hunk_header_newline(rcs.diff(version_a, version_b)))
            except SimpleRCSCorruptionError as exc:
                # Same reasoning as get_version's own handling above.
                logger.error("diff_versions: SimpleRCS reported corrupted history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc
            except (KeyError, ValueError) as exc:
                # Same reasoning as get_version's own identical fix (see
                # that method's extensive comment) -- rcs.diff() internally
                # reconstructs both endpoints via the same checkout() path
                # that can raise a bare KeyError('text')/ValueError on a
                # non-HEAD block whose header parses cleanly but whose
                # delta/text value is malformed (found auditing this in
                # round 21).
                logger.error(
                    "diff_versions: SimpleRCS raised %s diffing %r..%r of %r -- likely a malformed delta block",
                    type(exc).__name__,
                    version_a,
                    version_b,
                    rel_path,
                )
                raise StorageCorruptionError(
                    rel_path,
                    f"versions {version_a!r}/{version_b!r} appear corrupted and cannot be safely diffed",
                ) from exc
            except OSError as exc:
                # Same reasoning as write_page()'s identical guard (see
                # that call's own extensive comment) -- found auditing
                # this in round 17.
                logger.error("diff_versions: OS error reading history for %r: %s", rel_path, exc)
                raise StorageAccessError(rel_path) from exc
            finally:
                if rcs is not None:
                    self._close_in_finally(rcs, rel_path)

    def _read_page_content_within_aggregate_budget(
        self, path: str, total_bytes_read: int
    ) -> tuple[str | None, int, bool]:
        """Reads ONE page's content for get_backlinks()/get_link_graph()'s
        own scan loop -- factored out here so both share ONE enforcement of
        `_MAX_AGGREGATE_SCAN_BYTES` (see that constant's own docstring for
        the full round-41 finding and design rationale) instead of each
        needing its own copy of this logic. Must be called under
        `self._lock_for(path)` already held, and only after the caller's
        own `_safe_exists()` check has already confirmed the page wasn't
        deleted since the `list_page_paths()` snapshot -- this function
        itself only ever handles the TWO cases that follow that point:
        "unreadable" (an `OSError`/`UnicodeDecodeError` reading an
        existing file, e.g. a non-UTF-8 `*.md`) and, new in round 41,
        "skipped because the aggregate budget is already spent". Both
        return `None` for content -- from BOTH call sites' own perspective
        the two cases are handled identically further down (the page
        stays a valid resolution TARGET/graph node, it just isn't scanned
        as a link/tag SOURCE), so collapsing them onto the same `None`
        return here doesn't lose any distinction either caller actually
        needs.

        Returns `(content_or_None, new_total_bytes_read, was_budget_drop)`.
        `new_total_bytes_read` must be threaded into the caller's NEXT
        call -- this function has no state of its own to carry it across
        calls in (a mutable default argument or instance attribute would
        wrongly leak one call's running total into a LATER, unrelated
        get_backlinks()/get_link_graph() call, or race between two
        concurrent ones). `was_budget_drop` is `True` only when THIS
        specific call was skipped for being over budget -- distinct from
        an ordinary unreadable-file `None`, so the caller can log a single
        summary at the end of its own loop ("N pages skipped: budget"),
        not one log line per page once the budget trips (which, for a
        corpus large enough to exceed a 500MB budget in the first place,
        could itself be thousands of near-identical lines).

        Checks the file's SIZE (a cheap `stat()` call) against the
        remaining budget BEFORE ever calling `read_text()` -- found
        auditing this in round 43: the round-41 version of this check
        only compared `total_bytes_read` (the sum of *previous* reads)
        against the budget, with nothing bounding the size of THIS read
        itself. A single oversized page file -- this module's own
        docstring already treats a page placed directly on disk,
        bypassing `write_page()`'s ~20MB `_MAX_CONTENT_BYTES` cap
        entirely (that cap only ever applies to writes THROUGH this
        app's own API), as a first-class, expected scenario, not a
        contrived one -- could defeat the ENTIRE aggregate budget in one
        shot: even as the very FIRST page scanned (`total_bytes_read ==
        0`, comfortably "within budget" by the old check's own math), an
        arbitrarily large file would still be read into memory WHOLE by
        `read_text()` before the NEXT iteration's check ever got a
        chance to notice the overrun -- the exact unbounded-memory
        outcome `_MAX_AGGREGATE_SCAN_BYTES` exists to prevent in the
        first place, just triggered by ONE file instead of many
        near-cap ones. Comparing `total_bytes_read + file_size` against
        the budget up front closes this: an oversized file is skipped
        (treated as a budget-drop) BEFORE any of its content is ever
        read into memory, regardless of how much budget was otherwise
        still available.

        `stat().st_size` (raw on-disk bytes), not `len(content.encode(
        "utf-8"))` (only knowable AFTER the read this check exists to
        avoid) -- a deliberate, always-SAFE over-estimate for content
        containing `\\r\\n`: `Path.read_text()`'s default universal-
        newline translation collapses `\\r\\n` to `\\n`, so the actual
        POST-read byte count can be strictly smaller than the raw file
        size for CRLF-heavy content (a real, common shape now that round
        43 also fixed `content`/`message` to allow `\\r` at the API
        level) -- but erring toward treating a file as slightly LARGER
        than it will actually turn out to be, never smaller, is exactly
        the conservative direction a budget check should err in.
        """
        if total_bytes_read >= _MAX_AGGREGATE_SCAN_BYTES:
            return None, total_bytes_read, True
        page_path = self._page_fs_path(path)
        file_size = self._stat_size_or_none(page_path)
        if file_size is None:
            return None, total_bytes_read, False
        if total_bytes_read + file_size > _MAX_AGGREGATE_SCAN_BYTES:
            return None, total_bytes_read, True
        try:
            content = page_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None, total_bytes_read, False
        return content, total_bytes_read + len(content.encode("utf-8")), False

    def _stat_size_or_none(self, fs_path: Path) -> int | None:
        """`fs_path`'s on-disk byte size, or `None` if it cannot be `stat()`'d.

        Shared by `_read_page_content_within_aggregate_budget()` and
        `_embed_source_for_scan()`'s size-before-read budget checks (round
        46) -- both need the identical "ask the filesystem how big this is,
        without reading it" step, and had grown two independent copies of
        it (the embed-budget one written three rounds behind the
        aggregate-budget one it mirrors, during which the bug that gap left
        open stayed live).

        Takes the already-resolved `Path`, not a page-relative `str` (round
        46, found on review): `_read_page_content_within_aggregate_budget()`
        already builds one via `_page_fs_path()` to pass to its OWN
        subsequent `read_text()` call, and taking a `str` here would force it
        to throw that away and rebuild an equivalent `Path` a second time for
        the same read. `_embed_source_for_scan()` does NOT get the same
        win -- it builds a `Path` here only to hand this helper, then still
        calls the string-taking `self.read_page(path)` for the actual read,
        which independently re-resolves the same path internally
        (`_normalize_rel_path()` + `_page_fs_path()`) -- because unlike a raw
        `read_text()`, `read_page()` also owns this page's lock and history
        metadata, so there is no lower-level, Path-accepting read to hand the
        already-built one to without reimplementing that method's own error
        handling here. Asymmetric on purpose, not an oversight left behind.

        An `OSError` here becomes `None`, and what that means is the
        CALLER's to decide -- classifying it is not this helper's job. The
        two callers decide differently, which this used to describe as if
        they did not (round 47): `_embed_source_for_scan()` falls through to
        `self.read_page(path)`, which raises the properly-typed error for
        whatever the real problem was.
        `_read_page_content_within_aggregate_budget()` returns on
        `None` BEFORE its own `read_text()`, so nothing raises there --
        a page it cannot even `stat()` is folded into that method's ordinary
        unreadable outcome (`(None, total, False)`), exactly where its own
        `except (OSError, UnicodeDecodeError)` would have put it anyway.
        """
        try:
            return fs_path.stat().st_size
        except OSError:
            return None

    def _own_content_for_alias_index(self, rel_path: str, total_bytes_read: int) -> list[tuple[str, str]]:
        """`get_backlinks`'s target page as one `(path, content)` pair, or `[]`.

        Empty for a page that doesn't exist (asking for the backlinks of a
        not-yet-created page is a supported, documented case -- see
        `get_backlinks`) or whose content can't be read: a page with no
        readable frontmatter declares no aliases, which is not an error and
        must not fail the surrounding call.

        Also empty when the call's remaining aggregate budget cannot pay for
        it. `total_bytes_read` is what `get_backlinks`'s scan loop has already
        spent, and this read is the one page that loop deliberately skips, so
        until round 47 it was the only page in the call charged to nobody:
        one request's peak was `_MAX_AGGREGATE_SCAN_BYTES` PLUS the whole
        target file, whose on-disk size is unbounded (a page synced straight
        into the vault bypasses `schemas.py`'s per-write cap -- this module's
        docstring treats that as first-class). Measured before the fix: a
        400KB target was read whole with the budget monkeypatched to 1000
        bytes. Gating it here also makes the two views agree -- with the
        budget spent, `get_link_graph()` already drops that page's `aliases:`
        and reports the link unresolved, while this method resolved it.
        """
        page_path = self._page_fs_path(rel_path)
        file_size = self._stat_size_or_none(page_path)
        if file_size is None:
            # Cannot even `stat()` it -- a page that isn't there (the
            # documented not-yet-created case) or one whose own file is
            # unreadable. Either way it declares no aliases, which is the
            # same `[]` the `except` below returns.
            return []
        if total_bytes_read + file_size > _MAX_AGGREGATE_SCAN_BYTES:
            logger.error(
                "get_backlinks(%r): aggregate content-scan budget (%d bytes) exceeded before reading the "
                "target's own frontmatter -- any alias it declares will not resolve for this call",
                rel_path,
                _MAX_AGGREGATE_SCAN_BYTES,
            )
            return []
        try:
            return [(rel_path, self.read_page(rel_path).content)]
        except WikiStorageError:
            return []

    def get_backlinks(self, path: str) -> list[str]:  # noqa: C901 -- the asset-embed skip added one branch
        rel_path = self._normalize_rel_path(path)
        all_paths = self.list_page_paths()
        # NFC-normalized once, reused below -- see the `resolved ==
        # rel_path` comparison further down for why this class of
        # comparison needs it (found auditing this in round 10: comparing
        # `other`/`resolved` against a raw, un-normalized `rel_path` here
        # is the exact same gap markup.resolve_target_path() already
        # closed for its OWN internal matching, just not propagated to
        # this file's own use of it -- see that function's docstring on
        # why composition mismatches are "just a bug, not a design
        # choice", unlike the deliberately-deferred case-insensitive-
        # filesystem-aliasing question, GPC-191).
        rel_path_nfc = unicodedata.normalize("NFC", rel_path)

        # Two passes, not one -- found auditing this in round 22, the
        # exact same hazard round 20 already fixed for get_link_graph()
        # (see that method's own extensive comment on why -- this method
        # was the one sibling never given the equivalent treatment). A
        # single pass building `all_paths_index` from the raw `all_paths`
        # snapshot BEFORE the scan loop even starts, then resolving each
        # page's freshly-read content against that same up-front index as
        # it goes, meant: if some OTHER page participating in
        # resolve_target_path()'s ambiguity tie-break (`min(candidates)`)
        # is deleted by a concurrent delete_page() after the snapshot but
        # before the scan reaches the page linking to it, the stale index
        # keeps resolving against a page that's already gone by the
        # moment the link's owning page is actually read -- producing a
        # backlinks result that doesn't correspond to the wiki's state at
        # either the call's start OR any instant during the scan. Reading
        # every OTHER page's content FIRST, into `page_content` below, and
        # only building `all_paths_index` from the set of paths that were
        # actually still readable, closes that off exactly like
        # get_link_graph()'s own fix.
        # `str | None`, not just `str` -- found auditing this in round 30,
        # the exact same distinction get_link_graph() was already hardened
        # for in round 20 (see that method's own extensive comment): a page
        # that still EXISTS but whose content can't be read (a non-UTF-8
        # *.md file -- this module's own docstring treats "a real filesystem
        # ... friendly to being opened directly in an editor, synced via
        # Dropbox/JuiceFS" as a first-class scenario, not a contrived one --
        # or some other transient OSError unrelated to deletion) is a
        # DIFFERENT case from a page that's genuinely gone: `markup.
        # build_target_index()`/`resolve_target_path()` only ever need a
        # page's PATH STRING to serve as a valid link-resolution TARGET,
        # never its content (content is only needed to scan a page as a
        # link SOURCE) -- so an unreadable-but-existing page must stay a
        # valid resolution target for OTHER pages' ambiguous `[[link]]`s,
        # even though it can't be scanned as a source of its OWN links. A
        # bare `continue` here used to drop such a page from `page_content`
        # entirely -- and therefore from `confirmed_paths`/`index_paths`,
        # silently removing it from `resolve_target_path()`'s own
        # `min(candidates)` ambiguity tie-break -- so a same-basename
        # collision where the alphabetically-first (correctly winning) page
        # happened to be unreadable instead misattributed the backlink to
        # the OTHER, readable page: verified live, `get_link_graph()`
        # correctly resolved a `[[keep]]` link to the alphabetically-first
        # `aaa/keep.md` (unreadable) while `get_backlinks('bbb/keep.md')`
        # (the readable, WRONG page) incorrectly reported the same link as
        # its own -- the identical link double-counted/misattributed
        # instead of correctly belonging only to `aaa/keep.md`.
        page_content: dict[str, str | None] = {}
        # This call's own running total, threaded through
        # `_read_page_content_within_aggregate_budget()` -- see
        # `_MAX_AGGREGATE_SCAN_BYTES`'s own docstring for the round-41
        # finding this enforces. `budget_dropped` counts pages skipped
        # SPECIFICALLY for being over budget (not for an ordinary
        # unreadable-file reason), so the single summary log line below
        # can say something more useful than "some pages were skipped".
        total_bytes_read = 0
        budget_dropped = 0
        for other in all_paths:
            if unicodedata.normalize("NFC", other) == rel_path_nfc:
                continue
            # Locked for the same reason read_page() is: consistency with
            # the rest of this file's convention, not because a torn read
            # of the .md file itself is possible (it's replaced atomically
            # — see _atomic_write). Contention is spread across whichever
            # *other* page is being scanned, not the page backlinks were
            # requested for.
            with self._lock_for(other):
                if not self._safe_exists(self._page_fs_path(other), other):
                    # Deleted by a concurrent delete_page() sometime after
                    # the list_page_paths() snapshot above -- unlike the
                    # unreadable-but-existing case below, a genuinely
                    # deleted page must NOT remain a valid resolution
                    # target either (that would resurrect a phantom link
                    # target), so this one case is still excluded entirely,
                    # matching get_link_graph()'s own identical check.
                    continue
                # Covers BOTH "some non-.md-editor-written file matched the
                # *.md glob but isn't valid UTF-8 text" (or a transient
                # OSError unrelated to deletion, already ruled out by the
                # _safe_exists() check just above) AND, new in round 41,
                # "the aggregate content-scan budget is already spent" --
                # `None` either way, not a dropped dict entry -- see this
                # loop's own comment above for why the page must still
                # remain a valid resolution TARGET regardless of which of
                # the two reasons applies.
                content, total_bytes_read, was_budget_drop = self._read_page_content_within_aggregate_budget(
                    other, total_bytes_read
                )
                page_content[other] = content
                if was_budget_drop:
                    budget_dropped += 1
        if budget_dropped:
            logger.error(
                "get_backlinks(%r): aggregate content-scan budget (%d bytes) exceeded -- "
                "%d page(s) skipped as link sources for this call (each still counted as a "
                "valid backlink TARGET)",
                rel_path,
                _MAX_AGGREGATE_SCAN_BYTES,
                budget_dropped,
            )

        confirmed_paths = sorted(page_content)
        # `confirmed_paths`, PLUS `rel_path` itself if it was in the
        # original snapshot -- NOT `confirmed_paths` alone. `rel_path`
        # (the very page backlinks were requested FOR) is deliberately
        # excluded from `page_content` above (its own content is never a
        # link SOURCE worth scanning -- a page can't backlink to itself
        # meaningfully), but it must still be a valid resolution TARGET
        # for OTHER pages' ambiguous links, exactly as it was in the
        # original single-pass version of this method (which built its
        # index from the full, unfiltered `all_paths`). Found auditing
        # this while fixing the race above: an early draft of that fix
        # built the index from `confirmed_paths` alone, which silently
        # DROPPED `rel_path` from the candidate pool entirely -- breaking
        # resolve_target_path()'s own `min(candidates)` ambiguity tie-break
        # whenever `rel_path` was the alphabetically-first (i.e. WINNING)
        # side of a same-basename collision, making an ambiguous
        # `[[link]]` that should resolve to `rel_path` silently resolve to
        # the OTHER colliding page instead, and get_backlinks(rel_path)
        # wrongly report no backlinks at all
        # (test_backlinks_not_yet_created_page_does_not_steal_an_ambiguous_
        # real_match caught this immediately). Not revalidated against a
        # fresh existence check the way `confirmed_paths` is: the only read
        # of `rel_path` in this method is the lazy alias read below
        # (`also=`), which is skipped entirely whenever every link resolves
        # by filename -- so it is not a revalidation point anything here can
        # depend on. "Was in the initial list_page_paths() snapshot" is the
        # same freshness guarantee the original code always had for it, and
        # a page deleted since that snapshot can still win an ambiguous
        # `min()` here. (This comment used to say `rel_path` was never read
        # as content at all, which the `also=` thunk 45 lines below has
        # contradicted since aliases were added -- found auditing it in
        # round 47.)
        #
        # NFC-normalized membership check (`rel_path_nfc` against an
        # NFC-normalized copy of `all_paths`), not plain `rel_path not in
        # all_paths` -- found auditing this in round 43. Every OTHER
        # composition-sensitive comparison in this exact method already
        # NFC-normalizes both sides first (the self-skip check just above
        # the scan loop; the final `resolved == rel_path` match at the
        # bottom of this method) for precisely this reason -- this one
        # membership check was the sole straggler still comparing raw,
        # un-normalized strings. On a filesystem/authoring workflow where
        # the on-disk page name and the client-supplied `path` this
        # request resolved from carry different (but visually identical)
        # Unicode compositions -- an NFD-composed filename (some
        # filesystems/sync tools normalize writes this way) queried via
        # an NFC-typed URL, the common case for this exact deployment's
        # own Korean/Hangul content, per this codebase's own recurring
        # docstrings on the topic -- the plain-string check could wrongly
        # conclude `rel_path` was "not in the snapshot" even though it
        # genuinely IS the identical page, one composition removed.
        # Reproduces the EXACT `min(candidates)` ambiguity-tie-break bug
        # the comment above already describes for the "index built from
        # confirmed_paths alone" case: if `rel_path` is the
        # alphabetically-first side of a same-basename collision with
        # another real page, wrongly omitting it from `index_paths` here
        # flips an ambiguous `[[link]]` onto the OTHER, losing page
        # instead -- silently misattributing that backlink between two
        # entirely real pages.
        all_paths_nfc = {unicodedata.normalize("NFC", p) for p in all_paths}
        index_paths = confirmed_paths if rel_path_nfc not in all_paths_nfc else [*confirmed_paths, rel_path]
        # Built once, reused for every link of every OTHER page scanned
        # below -- not rebuilt from scratch inside the innermost loop on
        # every single link (see markup.build_target_index's own
        # docstring for why that used to be a real O(P^2 x L) performance
        # bug, not a style preference: found auditing this in round 16,
        # measured directly against a 1500-page fixture at 2.6s for one
        # get_backlinks() call).
        all_paths_index = markup.build_target_index(index_paths)
        rel_path_index = markup.build_target_index([rel_path])

        # `also=` -- `page_content` above skips `rel_path` itself (it's
        # scanned as a backlink TARGET, not as a link source), but that is
        # the very page whose `aliases:` an alias-form link elsewhere would
        # be resolving to. Read lazily, inside the cached build, so a call
        # where every link resolves by filename never touches it. Charged
        # against the SAME aggregate budget the loop above spent
        # `total_bytes_read` of -- the loop skips this page, so nothing else
        # in this call ever weighs it (round 47).
        alias_index = _alias_index_thunk(
            page_content, also=lambda: self._own_content_for_alias_index(rel_path, total_bytes_read)
        )

        backlinks = []
        for other in confirmed_paths:
            content = page_content[other]
            if content is None:
                # Unreadable (see the `str | None` comment above) -- stays
                # a valid resolution TARGET (already included in
                # `index_paths`/`all_paths_index` via `confirmed_paths`),
                # but there's no content here to scan it as a link SOURCE.
                continue
            for link in markup.extract_wikilinks(content):
                if markup.is_asset_embed(link):
                    # Not a link to a page. Only reachable at all if a page
                    # is literally named e.g. `diagram.png.md`, but then
                    # the renderer shows an image while this would report a
                    # backlink to that page -- the same disagreement, just
                    # rarer.
                    continue
                # resolve_target_path() only matches against pages that
                # actually exist. Resolve against the real page set first —
                # if that finds a match, it's authoritative (a real page
                # always wins over a hypothetical one, and correctly
                # reproduces resolve_target_path's own ambiguity handling
                # for name collisions between real pages). Only if nothing
                # real matches do we ask "would rel_path itself, if it
                # existed, be what this resolves to?" — this is what lets a
                # not-yet-created page still show correct backlinks (a link
                # to a name nothing real matches) without an earlier bug
                # where injecting rel_path into the *whole* candidate pool
                # could flip an unrelated real ambiguous match (e.g. two
                # existing pages sharing a basename) onto rel_path instead.
                #
                # `alias_index` rides on the FIRST call, not the second:
                # that makes the precedence real-page-by-filename >
                # real-page-by-alias > hypothetical-rel_path-by-filename.
                # A page that genuinely exists and answers to this name
                # has to win over a page that doesn't exist at all,
                # whichever way each was matched.
                resolved = markup.resolve_link(link, all_paths_index, alias_index) or markup.resolve_link(
                    link, rel_path_index
                )
                # NFC-normalized comparison, not plain `==` -- `resolved`
                # (when it comes from the `all_paths` branch above) is
                # whatever Unicode composition the target page actually
                # has on disk, which may differ from `rel_path`'s
                # composition (e.g. an NFD-composed filename vs. an
                # ordinary NFC-typed query/URL) while looking identical on
                # screen. See rel_path_nfc's own comment above.
                if resolved is not None and unicodedata.normalize("NFC", resolved) == rel_path_nfc:
                    backlinks.append(other)
                    break

        return sorted(backlinks)

    def get_recent_changes(self, limit: int | None = None) -> list[PageInfo]:
        changes = sorted(self.list_pages(), key=lambda page: page.date, reverse=True)
        return changes[:limit] if limit is not None else changes

    def _refuse_if_destination_appeared(
        self,
        dest: str,
        dest_page: Path,
        dest_hist: Path,
        *,
        moved_live_file: bool,
    ) -> None:
        """`move_page()`'s destination gates, re-run immediately before a rename.

        Round 52. The gates at the top of `move_page()` answer "is this name
        free" once, and then a lot of real I/O happens before the two
        `os.rename()` calls that act on the answer -- and `os.rename()`
        silently replaces whatever is at the destination. This is the same
        re-check `_atomic_write()` does with its witness, in the one place
        that had no equivalent, and it is as tight as that one: what remains
        is the rename syscall itself.

        `moved_live_file` says which rename is next. Before the FIRST one both
        destinations must still be free; before the second the live file is
        already at `dest_page` -- this method put it there -- so only the
        history path is still expected to be empty, and refusing there leaves
        the page split exactly as the `OSError` branch beside it already does.
        """
        if not moved_live_file and self._safe_exists(dest_page, dest):
            logger.error(
                "move_page: a live file appeared at the destination %r after this move's own "
                "checks passed and before its rename -- refusing rather than renaming over it, "
                "which would destroy it with no history entry anywhere",
                dest,
            )
            raise DestinationExistsError(dest)
        if self._safe_exists(dest_hist, dest):
            logger.error(
                "move_page: a history (.srcs) file appeared at the destination %r after this "
                "move's own checks passed and before its rename -- refusing rather than renaming "
                "over it, which would destroy that page's entire past%s",
                dest,
                (
                    "; the live file has ALREADY been moved, so this page's content is at its new "
                    "path while its history is still under the old one"
                    if moved_live_file
                    else ""
                ),
            )
            raise DestinationExistsError(dest, occupied_by_history=True)

    def move_page(  # noqa: C901 -- the same precondition-gate branching write_page's own noqa covers
        self,
        path: str,
        new_path: str,
        *,
        author: str,
        if_match: str | None = None,
        rewrite_links: bool = False,
    ) -> MoveResult:
        """See `WikiStorage.move_page`'s contract.

        Three things happen here, in this order and NOT all under one lock,
        which is the part worth understanding before changing anything:

        1. BACKLINKS ARE COMPUTED FIRST, before any lock is taken and
           before anything moves. Not a style choice: `get_backlinks()`
           resolves `[[links]]` against the pages that currently exist, so
           once the source path is gone a link to its old name resolves to
           nothing and the answer is unconditionally `[]`. Asking
           afterwards would always report "nothing linked here".

        2. THE MOVE ITSELF runs under `_locked_for_write_all(source, dest)`
           -- both paths' full prefix sets, taken together in one sorted
           acquisition. See that method for why nesting two single-path
           acquisitions instead would deadlock.

        3. LINK REWRITING happens after that lock is RELEASED, because each
           rewrite is an ordinary `write_page()` that takes its own locks.
           Doing it while still holding the move's locks self-deadlocks the
           moment a rewritten page shares a directory prefix with either
           path (`notes/a.md` moving, `notes/b.md` being rewritten -- both
           want `_lock_for("notes")`, which is not reentrant).

        The cost of 1 and 3 sitting outside the critical section is a
        window in which someone adds a link to the old name and it is not
        reported or rewritten. That is the correct trade: the alternative
        is a lock held across a full wiki scan plus N page writes, i.e. the
        whole wiki stalled for the duration of one rename.

        The move is two `rename()` calls, each atomic on its own, with no
        transaction across the pair -- SimpleRCS offers no rollback and
        this class documents that limitation everywhere else too. The live
        `.md` moves FIRST, deliberately: a crash between the two leaves the
        page readable at its new name with its history still under the old
        one (recoverable, and `reconcile()` will at least capture the
        content), whereas the other order would leave content at the old
        name with its history already gone from under it, where the next
        write seeds a NEW history and splits the page permanently.
        """
        source = self._normalize_rel_path(path)
        dest = self._normalize_rel_path(new_path)
        if source == dest:
            raise InvalidPagePathError(new_path, "a page cannot be moved onto itself")
        # Round 56, and the DESTINATION PATH is a caller-supplied field
        # here exactly like `author` is -- which is not obvious, and is
        # why it is spelled out. `_commit_move_tombstone()` records the
        # move as `log=f"[moved to {dest}]"`, so the new name is committed
        # as text into the OLD page's history. Measured:
        # `move_page("old.md", "server @home.md")` returns a successful
        # `MoveResult` -- the page really does move, and the caller is
        # told nothing -- while `get_history("old.md")` raises from then
        # on, permanently. The one shape in this round that reports
        # success and destroys a page in the same call.
        #
        # Checked before `get_backlinks()`, which is a full wiki scan: a
        # move that cannot be logged is not going to happen, so there is
        # no reason to pay for it first.
        self._refuse_unstorable_text(
            source,
            (("author", author), ("destination path", f"[moved to {dest}]")),
        )

        backlinks = self.get_backlinks(source)

        source_page, dest_page = self._page_fs_path(source), self._page_fs_path(dest)
        source_hist, dest_hist = self._history_fs_path(source), self._history_fs_path(dest)

        with self._locked_for_write_all(source, dest):
            # The destination's own collision gates, same two `write_page()`
            # runs before opening SimpleRCS and for the same reason.
            self._check_no_directory_collision(dest, dest_page, caller="move_page")
            self._check_no_history_directory_collision(dest)

            if not self._safe_exists(source_page, source):
                raise PageNotFoundError(source)
            if self._safe_exists(dest_page, dest):
                raise DestinationExistsError(dest)
            if self._safe_exists(dest_hist, dest):
                # No live file but real history: a soft-deleted page. It is
                # invisible to GET, so a caller can reasonably think this
                # name is free -- and moving onto it would overwrite that
                # page's entire past, the one thing this storage's
                # never-destroy-history rule forbids.
                raise DestinationExistsError(dest, occupied_by_history=True)
            # The third way a destination can be unavailable -- found
            # auditing this in round 47. The two gates above are byte-exact
            # on `dest` itself; this one refuses a `dest` that is free as
            # bytes but renders identically to a DIFFERENT entry already in
            # that directory. Reached only once `_safe_exists(dest_page)`
            # has come back False, i.e. only for a name being created.
            #
            # `allow=source` is what keeps the canonicalizing self-rename
            # (`move_page(NFD, NFC)` on ONE page) working -- the only entry
            # it excuses is the source itself. The `source == dest` guard at
            # the top of this method cannot do that job and must not be made
            # to: it is byte equality, and the entire point of this operation
            # is that the two spellings are NOT byte-equal, so folding it to
            # NFC would reject the canonicalizing rename outright.
            #
            # Directory gate first, same ordering argument as `write_page()`'s.
            # It takes no `allow=`: the source's own directory is exactly the
            # entry that must NOT be excused here -- moving a page from
            # `노트(NFD)/` into a new `노트(NFC)/` is the folder-canonicalizing
            # workflow this gate deliberately refuses in favour of an
            # out-of-band directory rename (see its docstring's own THE TRADE
            # THIS TAKES).
            self._check_no_directory_composition_twin(dest, caller="move_page", operation="move")
            self._check_no_composition_twin(dest, dest_page, caller="move_page", operation="move", allow=source)

            self._refuse_if_hard_linked(source_page, source)
            history_exists = self._safe_exists(source_hist, source)
            if history_exists:
                self._refuse_if_hard_linked(source_hist, source, what="history (.srcs) file")

            try:
                source_hist.parent.mkdir(parents=True, exist_ok=True)
                rcs = self._open_history(source_hist)
            except OSError as exc:
                logger.error("move_page: filesystem rejected history path for %r: %s", source, exc)
                raise InvalidPagePathError(source, "filesystem rejected this path (see server logs)") from exc
            except ValueError as exc:
                logger.error("move_page: SimpleRCS raised ValueError opening history for %r: %s", source, exc)
                raise StorageCorruptionError(source, str(exc)) from exc

            try:
                existing = rcs.log(limit=1) if history_exists else []
                if existing and not (existing[0].get("author") or existing[0].get("date")):
                    logger.error(
                        "move_page: HEAD entry for %r looks corrupted (blank author and date) -- "
                        "likely SimpleRCS's HEAD-detection false-positive bug, refusing to move it",
                        source,
                    )
                    raise StorageCorruptionError(
                        source,
                        "the page's current history entry appears corrupted and cannot be safely "
                        "moved -- contact an administrator if this persists",
                    )
                # Evaluated BEFORE the capture below, against the version
                # the caller actually saw. Capturing first would let a
                # drifted page bump its own version and then fail the
                # caller's perfectly accurate If-Match.
                current_version = existing[0]["ver"] if existing else ""
                if if_match is not None and not _if_match_satisfied(if_match, current_version):
                    # `_remove_stray_zero_commit_history_file()`, guarded on
                    # `not history_exists` -- found auditing this in round
                    # 47, and the exact fix `delete_page()`'s structurally
                    # identical 412 branch already carries from round 35.
                    # `SimpleRCS(str(source_hist))` above physically created
                    # a header-only, zero-commit `.srcs` the moment it was
                    # constructed, IF none existed (the "placed directly on
                    # disk / Dropbox-JuiceFS sync" page this module treats
                    # as first-class). Rejecting the move here left that
                    # file behind permanently: `list_history_paths()` reports
                    # the path from then on, so once the live `.md` is later
                    # removed out of band, `external_changes()` reads a
                    # history that yields no commits, logs it, and returns
                    # `complete=False` -- the shape its own comment calls
                    # "what a corrupted `.srcs` looks like from here". A
                    # rejected move manufacturing a permanent false
                    # corruption signal is worse than the debris. Only when
                    # `not history_exists`: a real, pre-existing history file
                    # must never be touched (see that method's own docstring).
                    if not history_exists:
                        self._remove_stray_zero_commit_history_file(rcs, source_hist, source)
                    raise PageConflictError(
                        source,
                        expected_version=_normalized_expected_version(if_match),
                        current_version=current_version,
                    )
                # An edit made in an editor and not yet recorded must not be
                # lost to a rename -- same rule, same implementation, as
                # write_page's.
                status = self._capture_out_of_band_content(
                    rcs,
                    rel_path=source,
                    page_path=source_page,
                    history_path=source_hist,
                    existing=existing,
                    history_exists=history_exists,
                    page_exists_live=True,
                    caller="move_page",
                    corruption_detail=(
                        "the page's content appears to trigger a storage engine bug and could not "
                        "be safely preserved -- the page was NOT moved; contact an administrator"
                    ),
                ).status
                head = rcs.log(limit=1) if (existing or status == "captured") else []
                version = head[0]["ver"] if head else ""
            except SimpleRCSCorruptionError as exc:
                logger.error("move_page: SimpleRCS reported corrupted history for %r: %s", source, exc)
                raise StorageCorruptionError(source, str(exc)) from exc
            except OSError as exc:
                logger.error("move_page: OS error reading history for %r: %s", source, exc)
                raise StorageAccessError(source) from exc
            finally:
                self._close_in_finally(rcs, source)

            # A history file with no commits is not history -- it is the
            # empty file SimpleRCS's constructor just created, and the only
            # way to still have one here is a live file that isn't UTF-8
            # (so the capture had nothing to commit). Moving it would hand
            # the destination a zero-commit `.srcs`, a state this class
            # otherwise goes out of its way to clean up.
            has_history = bool(version)
            if not has_history:
                self._remove_stray_zero_commit_history_file(rcs, source_hist, source)

            try:
                dest_page.parent.mkdir(parents=True, exist_ok=True)
                # The destination gates re-run in the instant before the
                # rename -- round 52, and the same fix round 51 made for
                # `_atomic_write()`, at the one pair of renames that never
                # got it. The gates at the top of this method
                # (`DestinationExistsError`, both halves) ran BEFORE the
                # SimpleRCS open, `rcs.log()`, the If-Match check, the whole
                # out-of-band capture (a real `checkout()`+`commit()`), the
                # stray-history cleanup and this `mkdir` -- the same real
                # I/O that round 51 measured as most of a write. `Path.rename`
                # is `os.rename`, which on POSIX silently REPLACES an
                # existing destination, so a note Obsidian/Dropbox/rsync
                # created at `dest` inside that window was destroyed with no
                # capture (the destination has no `.srcs` to capture into),
                # no history entry, no log line and a clean `MoveResult`
                # returned. The history half is worse in kind: it is the
                # "would overwrite that page's entire past" that
                # `DestinationExistsError`'s own docstring calls the one
                # thing this storage's never-destroy-history rule forbids.
                #
                # Cannot false-positive: nothing between the gates and here
                # creates either destination path -- the capture and the
                # commits only ever touch the SOURCE's `.srcs`, and this
                # `mkdir` makes the parent directory, not the file.
                self._refuse_if_destination_appeared(dest, dest_page, dest_hist, moved_live_file=False)
                source_page.rename(dest_page)
            except OSError as exc:
                logger.error("move_page: could not move the live file %r -> %r: %s", source, dest, exc)
                raise InvalidPagePathError(new_path, "filesystem rejected this path (see server logs)") from exc

            if has_history:
                try:
                    dest_hist.parent.mkdir(parents=True, exist_ok=True)
                    # Re-checked again for its own rename: the live rename
                    # above and this `mkdir` are between the check and here.
                    # Refusing now leaves the page split (content moved,
                    # history not), which is exactly what the `except OSError`
                    # below already documents as this method's failure shape
                    # -- and strictly better than the alternative, which is
                    # overwriting somebody's entire version history.
                    self._refuse_if_destination_appeared(dest, dest_page, dest_hist, moved_live_file=True)
                    source_hist.rename(dest_hist)
                except OSError as exc:
                    # The live file has already moved and there is no
                    # rollback (see this method's docstring). Say so loudly
                    # rather than reporting a clean move over a split page.
                    logger.error(
                        "move_page: moved the live file %r -> %r but could NOT move its history "
                        "(%s) -- the page's content is at its new path while its history is still "
                        "under the old one",
                        source,
                        dest,
                        exc,
                    )
                    raise StorageAccessError(source) from exc

            tombstone_version = self._commit_move_tombstone(source, source_hist, dest, author=author)

            # The same cleanup `delete_page()` ends with, and for the same
            # reason -- found auditing this in round 47. `write_page()`'s
            # `page_path.parent.mkdir(parents=True)` creates real
            # directories for a nested page, and the rename above empties
            # the source's own parent exactly the way `delete_page()`'s
            # `unlink()` does: `move_page("foo.md/bar.md", "bar.md")` moves
            # the only file out of `root/foo.md/`. Left behind, that empty
            # directory makes `_check_no_directory_collision()`'s reverse
            # check (`page_path.is_dir()`) reject a later flat page at that
            # exact name FOREVER, with a message claiming a page is nested
            # under `foo.md` when the wiki has none, and no API-level way to
            # recover. Round 35 added the cleanup to `delete_page()`; this
            # method (the OTHER operation that removes a live file from a
            # directory) came later and never joined it. Best-effort and
            # silent on any failure, including the ordinary "still holds a
            # sibling page" case -- see the helper's own docstring.
            self._remove_empty_ancestor_directories(source_page.parent)

        rewritten = self._rewrite_backlinks(backlinks, source, dest, author=author) if rewrite_links else []
        return MoveResult(
            path=dest,
            old_path=source,
            version=version,
            tombstone_version=tombstone_version,
            backlinks=backlinks,
            rewritten=rewritten,
        )

    def _commit_move_tombstone(self, source: str, source_hist: Path, dest: str, *, author: str) -> str:
        """Leaves `[moved to <dest>]` at the path the page just left.

        Mirrors `delete_page()`'s `[deleted]` tombstone: a bracketed,
        machine-recognizable marker in the log field is already how this
        storage records "the system did this, a person did not type it".
        `GET` on the old path still reports the page as gone -- there is no
        live file -- but "where did it go" now has an answer for anyone
        following an old link or bookmark.

        The history file this writes is BRAND NEW: the page's real `.srcs`
        was just renamed out from under this path, so there is nothing here
        to append to and nothing that can be overwritten.

        Failures are logged and swallowed rather than raised. By this point
        the page has already moved, successfully and durably; refusing to
        report that because a signpost could not be written would tell the
        caller their move failed when it did not. An empty
        `tombstone_version` in the result is how that shows up.

        That includes the CLOSE, which is the one failure this docstring
        used to promise and not deliver -- found auditing it in round 47.
        `_close()` maps a close-time flush failure (ENOSPC/EIO on the
        buffered write `stream.close()` flushes) to `StorageAccessError`,
        and `_close_in_finally()` re-raises it whenever nothing else was
        already propagating -- which is precisely the SUCCESS path here.
        The exception then unwound out of `move_page()` itself, so a fully
        completed, durable move was reported to the caller as a storage
        failure AND `_rewrite_backlinks()` never ran, leaving every
        `[[link]]` to the old name red while the caller believed nothing
        had happened. Caught and logged here, the same way
        `_remove_stray_zero_commit_history_file()` already guards its own
        `_close()` for the same reason (round 24).
        """
        try:
            source_hist.parent.mkdir(parents=True, exist_ok=True)
            rcs = self._open_history(source_hist)
        except (OSError, ValueError) as exc:
            logger.error("move_page: could not open a history file to record the move of %r: %s", source, exc)
            return ""
        try:
            rcs.commit("", author=author, log=f"[moved to {dest}]")
            return rcs.log(limit=1)[0]["ver"]
        except (SimpleRCSCorruptionError, OSError, KeyError, IndexError) as exc:
            logger.error("move_page: could not record a move tombstone at %r: %s", source, exc)
            return ""
        finally:
            try:
                self._close_in_finally(rcs, source)
            except StorageAccessError as close_exc:
                logger.error(
                    "move_page: failed to close the move-tombstone history file for %r -- the move "
                    "itself is already durable, so this is reported here and not raised: %s",
                    source,
                    close_exc,
                )

    def _rewrite_backlinks(self, backlinks: list[str], source: str, dest: str, *, author: str) -> list[str]:
        """Points every `[[link]]` that named `source` at `dest` instead.

        Runs with NO move lock held -- each rewrite is an ordinary
        `write_page()` taking its own locks, and doing this inside the
        move's critical section deadlocks (see `move_page`'s docstring).

        Per-page, not all-or-nothing: the move has already happened, so a
        page that cannot be rewritten is not a reason to leave every OTHER
        page pointing at a name that no longer exists. Each failure is
        logged and that page simply stays in `backlinks` without appearing
        in `rewritten`, which is exactly what the caller needs to know.

        The path index is built ONCE, from the post-move page list, so
        `retarget_wikilinks()` resolves against the wiki as it now is.
        `source` is deliberately still passed as the old path it matches
        on: the links being rewritten are precisely the ones that no longer
        resolve to anything.
        """
        rewritten = []
        # TWO indexes, deliberately. `path_index` adds `source` back --
        # gone from the listing by now, but it is what the links being
        # rewritten still resolve to, and without it nothing matches and
        # this silently rewrites nothing. `link_index` is the wiki as it
        # REALLY is after the move, and is what the replacement text is
        # chosen against: including the departed path there would make it a
        # rival for its own basename, so every rename would needlessly
        # qualify every link it touched (and a folder-only move, which
        # should change no text at all, would rewrite all of them).
        live_paths = self.list_page_paths()
        link_index = markup.build_target_index(live_paths)
        path_index = markup.build_target_index([*live_paths, source])
        alias_index = self.alias_index()
        for other in backlinks:
            try:
                page = self.read_page(other)
                content, _count = markup.retarget_wikilinks(
                    page.content,
                    old_path=source,
                    new_path=dest,
                    path_index=path_index,
                    link_index=link_index,
                    alias_index=alias_index,
                )
                if content == page.content:
                    # Compared on CONTENT, not on the match count the
                    # rewriter returns. Two different pages land here:
                    # one whose only mentions live somewhere the rewriter
                    # will not touch (an alias link, a code block), and one
                    # whose links matched but did not need to change --
                    # moving a page between folders WITHOUT renaming it
                    # leaves every `[[link]]` already correct, since
                    # resolution keys on filename. Reporting either as
                    # "rewritten" would claim an edit that never happened.
                    continue
                self.write_page(
                    other,
                    content,
                    author=author,
                    message=f"[link] {source} -> {dest}",
                    if_match=page.version,
                )
                rewritten.append(other)
            except (WikiStorageError, ValueError) as exc:
                logger.error("move_page: could not rewrite links in %r after moving %r: %s", other, source, exc)
        return rewritten

    def reconcile(self) -> ReconcileReport:
        """Sweeps every page, capturing any live file history doesn't know.

        See `WikiStorage.reconcile`'s contract. Cost is one `stat` and, for
        a page with history, one `checkout()` plus one file read per page
        -- the same request-time O(pages) shape `get_recent_changes()` and
        `get_link_graph()` already have (§4.1), measured at ~35ms over this
        wiki's 110 pages. There is no index to consult and none is built:
        the comparison is against the content itself, which is exact and
        needs no stored state to stay honest.

        A cheaper `mtime` pre-filter is deliberately NOT used. `.md` is
        written AFTER its `.srcs` on every ordinary write
        (`write_page()` commits, then `_atomic_write()`s), so
        "`.md` newer than `.srcs`" is true of every correctly-stored page
        in the wiki -- measured: 110 suspects out of 110, all false.
        Making mtime usable would mean recording an expected mtime per
        page, which is an index, which §4.1 exists to avoid.

        Per-page locking, not one lock for the sweep: a sweep is expected
        to run alongside live traffic, and holding every page's lock for
        the duration would stall the wiki for the whole scan to save
        nothing. Consequence, stated rather than hidden: the report is not
        a snapshot -- a page written after this sweep passed it is simply
        not in the report, and will be handled by that write's own capture
        or the next sweep. That is the correct trade for an idempotent,
        re-runnable operation.
        """
        captured: list[PageInfo] = []
        skipped: list[str] = []
        failed: list[ReconcileFailure] = []

        paths = self.list_page_paths()
        for rel_path in paths:
            try:
                page_info = self._reconcile_one(rel_path)
            except WikiStorageError as exc:
                # One page must not end the sweep -- see the contract in
                # storage/base.py. Caught as `WikiStorageError` (the base
                # of every error this class raises), not `Exception`: a
                # genuine bug in this code should still surface as a
                # crash rather than being filed as a per-page "failure"
                # that looks like a data problem on the user's disk.
                logger.error("reconcile: could not reconcile %r: %s", rel_path, exc)
                failed.append(ReconcileFailure(path=rel_path, reason=str(exc)))
                continue
            if page_info is None:
                continue
            if page_info.version:
                captured.append(page_info)
            else:
                # `_reconcile_one` reports a live file it could not read as
                # text by returning a version-less PageInfo -- see there.
                skipped.append(page_info.path)

        if captured or failed:
            logger.info(
                "reconcile: scanned %d page(s), captured %d out-of-band edit(s), skipped %d, failed %d",
                len(paths),
                len(captured),
                len(skipped),
                len(failed),
            )
        return ReconcileReport(scanned=len(paths), captured=captured, skipped=skipped, failed=failed)

    def _reconcile_one(self, path: str) -> PageInfo | None:  # noqa: C901 -- same shape as write_page's own noqa
        """One page's share of `reconcile()`.

        Returns the newly-committed version as a `PageInfo` when the live
        file was captured, a `PageInfo` with an EMPTY `version` when the
        file exists but isn't valid UTF-8 (the caller files that as
        "skipped" -- such a page still carries an uncaptured edit and must
        not be counted as in-sync), and `None` when there was nothing to
        do: the page is already in sync, or its live file has gone since
        `list_page_paths()` ran.
        """
        rel_path = self._normalize_rel_path(path)
        page_path = self._page_fs_path(rel_path)
        history_path = self._history_fs_path(rel_path)

        with self._locked_for_write(rel_path):
            # Same two collision gates `write_page()` runs before opening
            # SimpleRCS, and for the same reason: both can make a live
            # write impossible while the history commit still succeeds. A
            # sweep has even less excuse to leave that behind than a
            # user-initiated write, since nobody is watching it.
            self._check_no_directory_collision(rel_path, page_path, caller="reconcile")
            self._check_no_history_directory_collision(rel_path)

            if not self._safe_exists(page_path, rel_path):
                # Gone between `list_page_paths()` and now -- an ordinary
                # race for a sweep over a directory people are editing,
                # not an error. A page with history but no live file is
                # also just a soft-deleted page, which has nothing to
                # capture by definition.
                return None
            self._refuse_if_hard_linked(page_path, rel_path)

            history_exists = self._safe_exists(history_path, rel_path)
            if history_exists:
                self._refuse_if_hard_linked(history_path, rel_path, what="history (.srcs) file")

            try:
                history_path.parent.mkdir(parents=True, exist_ok=True)
                rcs = self._open_history(history_path)
            except OSError as exc:
                logger.error("reconcile: filesystem rejected history path for %r: %s", rel_path, exc)
                raise InvalidPagePathError(rel_path, "filesystem rejected this path (see server logs)") from exc
            except ValueError as exc:
                # SimpleRCS's constructor does real v2-header parsing on an
                # existing file and raises a bare ValueError for a header it
                # can't make sense of -- same mapping write_page() makes.
                logger.error("reconcile: SimpleRCS raised ValueError opening history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc

            try:
                existing = rcs.log(limit=1) if history_exists else []
                if existing and not (existing[0].get("author") or existing[0].get("date")):
                    # Same refusal to trust a corrupted HEAD peek that
                    # write_page()/delete_page() make. Committing on top of
                    # a phantom entry produces a duplicate version number
                    # and permanently breaks the page's history -- doing
                    # that unattended, to every page in the wiki, is the
                    # worst possible place for it.
                    logger.error(
                        "reconcile: HEAD entry for %r looks corrupted (blank author and date) -- "
                        "likely SimpleRCS's HEAD-detection false-positive bug, refusing to trust it",
                        rel_path,
                    )
                    raise StorageCorruptionError(
                        rel_path,
                        "the page's current history entry appears corrupted and cannot be "
                        "safely written over -- contact an administrator if this persists",
                    )
                status = self._capture_out_of_band_content(
                    rcs,
                    rel_path=rel_path,
                    page_path=page_path,
                    history_path=history_path,
                    existing=existing,
                    history_exists=history_exists,
                    page_exists_live=True,
                    caller="reconcile",
                    corruption_detail=(
                        "the page's content appears to trigger a storage engine bug and could "
                        "not be safely preserved -- it was left exactly as it is on disk; "
                        "contact an administrator to recover it directly from the filesystem"
                    ),
                ).status
                # Read INSIDE the try, while `rcs` is still open and still
                # guarded by the SimpleRCS/OSError handlers below.
                meta = rcs.log(limit=1)[0] if status == "captured" else None
            except SimpleRCSCorruptionError as exc:
                logger.error("reconcile: SimpleRCS reported corrupted history for %r: %s", rel_path, exc)
                raise StorageCorruptionError(rel_path, str(exc)) from exc
            except OSError as exc:
                logger.error("reconcile: OS error writing history for %r: %s", rel_path, exc)
                raise StorageAccessError(rel_path) from exc
            finally:
                self._close_in_finally(rcs, rel_path)

            if status != "captured" and not history_exists:
                # SimpleRCS's constructor already created a real,
                # header-only `.srcs` just by being opened above. For
                # write_page() that file is about to be filled in by the
                # caller's own commit, but a sweep that captured nothing
                # has no such commit coming -- leaving it behind would make
                # `get_history()` report `200 []` for a page
                # `GET /pages/{path}` still 404s on, and would do it for
                # every unreadable page in the wiki, on every sweep.
                #
                # Placed here, NOT in the `finally` above: on the exception
                # paths `status` is never assigned, and the capture may
                # ALREADY have committed (`_capture_out_of_band_content()`
                # raises `StorageCorruptionError` AFTER its own
                # `rcs.commit()`, deliberately, since SimpleRCS has no
                # undo). Cleaning up from a `finally` would delete that
                # just-written history -- destroying the only recorded copy
                # of the very content the capture existed to preserve. The
                # helper already runs this cleanup itself in the one place
                # it is unambiguously correct.
                self._remove_stray_zero_commit_history_file(rcs, history_path, rel_path)

        if status == "unreadable":
            # An empty `version` is the caller's signal for "skipped" --
            # see this method's docstring.
            return PageInfo(path=rel_path, version="", author="", date="")
        if meta is None:
            return None
        return PageInfo(
            path=rel_path,
            version=meta["ver"],
            author=meta.get("author") or _CAPTURE_AUTHOR,
            date=meta.get("date") or "",
            message=meta.get("log") or _CAPTURE_LOG,
        )

    def get_link_graph(self) -> LinkGraph:  # noqa: C901 -- round-20 ghost-node/race fix added branches
        # One pass over every page, building the whole graph at once --
        # deliberately not "call get_backlinks() once per page", which
        # would re-scan the entire wiki N times over for N pages. Same
        # underlying resolution rules as get_backlinks (resolve against
        # real pages; an unresolved link becomes its own node instead of
        # being dropped), just accumulated instead of filtered to one
        # target. Tags are collected in the same pass (same `content`
        # already in hand) rather than a second wiki-wide scan -- see
        # LinkGraph.page_tags.
        all_paths = self.list_page_paths()

        # Two passes, not one -- found auditing this in round 20. A single
        # pass building `all_paths_index` from the raw (unlocked, possibly
        # stale-by-the-time-it's-used) `all_paths` snapshot, then reading
        # each page's content and resolving links against that SAME index
        # as it goes, meant a page deleted by a concurrent delete_page()
        # after the snapshot but before this scan reached it still (a)
        # stayed in the returned `nodes` list (never revalidated, just
        # copied from the stale snapshot) and (b) still resolved as a
        # normal, live target for any OTHER page's [[wikilink]] to it
        # (`all_paths_index` still listed it) -- rendering a page that's
        # already gone (and 404s if clicked) identically to a real one in
        # the graph view, instead of the dashed/hollow "unresolved" style
        # that view deliberately uses to mark exactly that distinction.
        # Reading every page's content FIRST, into `page_content` below,
        # and only building `all_paths_index`/scanning links from the set
        # of paths that were actually still readable, closes that off: a
        # page removed anywhere in this window is simply never added to
        # `page_content`, so it can't end up in `nodes` OR be resolved
        # against as a link target either.
        # `str | None`, not just `str` -- a page that still exists but
        # whose content can't be read (a non-UTF-8 *.md file, or some
        # other OSError unrelated to it having been deleted) is a
        # DIFFERENT case from a page that's actually gone: it's still a
        # real node and a valid link TARGET for other pages, it just can't
        # be scanned as a SOURCE of its own tags/links -- unlike a
        # genuinely deleted page (which must be excluded from `nodes`
        # entirely, see this method's own comment above). `None` (not
        # skipping the dict entry) keeps such a page in `page_content`'s
        # keys -- and therefore in `nodes`/the resolution index below --
        # while the second pass's own `if content is None: continue` skips
        # extracting tags/links FROM it (found auditing this in round 20,
        # a regression a first draft of the above fix introduced: it
        # conflated "unreadable content" with "deleted", dropping a real,
        # still-live but non-UTF-8-encoded page out of the graph entirely).
        page_content: dict[str, str | None] = {}
        # Same aggregate-budget enforcement (and the same reasoning for
        # why it's threaded as local variables rather than instance
        # state) as get_backlinks() -- see
        # `_read_page_content_within_aggregate_budget()`'s own docstring.
        total_bytes_read = 0
        budget_dropped = 0
        for path in all_paths:
            with self._lock_for(path):
                if not self._safe_exists(self._page_fs_path(path), path):
                    # Deleted by a concurrent delete_page() sometime after
                    # the list_page_paths() snapshot above -- see this
                    # method's own extensive comment above for why this
                    # must be excluded entirely, not just skipped as a
                    # link source. Checked under this SAME lock
                    # acquisition delete_page() itself needs for the whole
                    # soft-delete operation, so no delete can complete
                    # between this check and the read just below.
                    continue
                # Same rationale as get_backlinks: don't let one bad file
                # (or, new in round 41, an exhausted aggregate scan
                # budget) break the graph for the whole wiki -- but keep
                # the page itself as a node (see the `str | None` comment
                # above).
                content, total_bytes_read, was_budget_drop = self._read_page_content_within_aggregate_budget(
                    path, total_bytes_read
                )
                page_content[path] = content
                if was_budget_drop:
                    budget_dropped += 1
        if budget_dropped:
            logger.error(
                "get_link_graph(): aggregate content-scan budget (%d bytes) exceeded -- "
                "%d page(s) skipped as link/tag sources for this call (each still counted "
                "as a graph node)",
                _MAX_AGGREGATE_SCAN_BYTES,
                budget_dropped,
            )

        confirmed_paths = sorted(page_content)
        # Built once, reused for every link of every page scanned below --
        # same reasoning (and the same measured 3x-pages-produces-24x-
        # latency scaling) as get_backlinks()'s identical fix just above;
        # see markup.build_target_index's own docstring.
        all_paths_index = markup.build_target_index(confirmed_paths)

        # Keeping the graph alias-aware matters beyond the correctness of
        # its edges: `unresolved` below is what the graph view draws as
        # "not created yet" nodes, and it is the check the linkBrain import
        # used to find its 550 red links. Without aliases here, every
        # alias-form link would keep showing up in that report as a missing
        # page -- making the one tool available for spotting real link
        # damage cry wolf.
        alias_index = _alias_index_thunk(page_content)

        unresolved: set[str] = set()
        edges: list[GraphEdge] = []
        seen_edges: set[tuple[str, str]] = set()
        page_tags: dict[str, list[str]] = {}

        for path in confirmed_paths:
            content = page_content[path]
            if content is None:
                continue
            tags = markup.extract_tags(content)
            if tags:
                page_tags[path] = sorted(tags)

            for link in markup.extract_wikilinks(content):
                if markup.is_asset_embed(link):
                    # An attachment embed is not an edge to anything: the
                    # renderer draws an `<img>`, and there is no page at
                    # the other end. Left in, every image in the wiki
                    # became its own dashed "missing page" node.
                    continue
                resolved = markup.resolve_link(link, all_paths_index, alias_index)
                # NFC-normalized BEFORE normalize_wikilink_target() (which
                # only ever appends/case-fixes the trailing ".md" -- it
                # never touches Unicode composition), on the unresolved
                # branch -- resolve_target_path() already NFC-normalizes
                # internally when deciding whether something resolves
                # (see build_target_index's own docstring), but the
                # *unresolved* branch here used to skip that same
                # normalization, so two links to the same not-yet-created
                # page typed in different (but visually identical) Unicode
                # compositions -- e.g. NFC-precomposed vs. NFD-decomposed,
                # a real, non-contrived scenario for this wiki's own
                # Korean content depending on which IME/editor produced
                # them, per this file's own recurring docstrings on the
                # topic -- produced two distinct "unresolved" node
                # identities for what a user sees as one missing page
                # (found auditing this in round 20; the identical
                # composition-mismatch class _lock_for()/get_backlinks()/
                # resolve_target_path() were all separately hardened
                # against in earlier rounds, but this one remaining call
                # site was missed).
                target = (
                    resolved
                    if resolved is not None
                    else markup.normalize_wikilink_target(unicodedata.normalize("NFC", link.target))
                )
                if target == path:
                    continue  # self-link: no information for a graph view
                if resolved is None:
                    unresolved.add(target)
                edge_key = (path, target)
                if edge_key in seen_edges:
                    continue  # multiple links to the same target -> one edge
                seen_edges.add(edge_key)
                edges.append(GraphEdge(source=path, target=target))

        return LinkGraph(
            nodes=confirmed_paths,
            unresolved=sorted(unresolved),
            edges=edges,
            page_tags=page_tags,
        )
