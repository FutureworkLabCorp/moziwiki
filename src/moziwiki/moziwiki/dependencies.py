"""FastAPI dependency providers.

`get_storage` is memoized per vault and its settings — the per-page lock
table that makes `LocalFileStorage` safe under concurrent requests lives on
the instance, so handing out a fresh instance per request would silently
defeat the locking. `get_settings` (config.py) is itself `lru_cache`d, so in
practice this resolves to one storage instance per process.
"""

from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Header, HTTPException

from moziwiki.config import Settings, _has_control_character, get_settings
from moziwiki.storage.base import WikiStorage
from moziwiki.storage.git import GitFileStorage, is_git_root
from moziwiki.storage.local import LocalFileStorage, _mode
from moziwiki.storage.rcs import GnuRcs, RcsFileStorage, RcsLite, has_rcs_history


@lru_cache
def _local_storage(root: str, history_dirname: str, engine: str, rcs_dir: str) -> LocalFileStorage:
    if engine == "auto":
        # An existing history wins, so a vault someone also keeps in git does not lose it from view.
        if _mode(Path(root) / history_dirname):
            engine = "srcs"
        elif has_rcs_history(Path(root), rcs_dir):
            engine = "rcslite"
        else:
            engine = "git" if is_git_root(Path(root)) else "srcs"
    if engine in ("rcs", "rcslite"):
        return RcsFileStorage(root, GnuRcs if engine == "rcs" else RcsLite, rcs_dir)
    storage = GitFileStorage if engine == "git" else LocalFileStorage
    return storage(root=root, history_dirname=history_dirname)


async def get_storage(settings: Annotated[Settings, Depends(get_settings)]) -> WikiStorage:
    # async, not sync: this does no I/O of its own (just an lru_cache
    # lookup), so it belongs on the event loop rather than costing a
    # threadpool slot. The blocking work happens later, inside the sync
    # route handlers that call into `storage`.
    return _local_storage(str(settings.root), settings.history_dirname, settings.engine, settings.rcs_dir)


def _fix_latin1_mojibake(value: str) -> str:
    """Recovers UTF-8 text a client sent as raw header bytes from the
    mojibake Starlette's `Headers` produces for it.

    Per the HTTP/ASGI wire format, header VALUES are technically Latin-1
    (ISO-8859-1) -- and that's exactly what Starlette's `Headers` class
    decodes every header with, unconditionally, before this function (or
    any other application code) ever sees the string. That's not a bug in
    Starlette; it's what the spec says the bytes mean. But it also means
    any client that sends a non-ASCII value as literal UTF-8 bytes in the
    header -- which is exactly what `curl -H "X-Wiki-Author: 홍길동" ...`,
    Python `requests`, and most non-browser HTTP clients do by default,
    with no client-side ASCII-safety check -- gets each UTF-8 BYTE decoded
    as its own separate Latin-1 codepoint by the time it reaches here:
    Korean "한글" (6 UTF-8 bytes) becomes the 6-character mojibake string
    "í\\x95\\x9cê¸\\x80", not "한글". Silently committing that mojibake as
    the page's permanent author metadata -- durably written into SimpleRCS
    history, with no "amend a past commit's metadata" operation to fix it
    after the fact -- contradicts the Unicode-correctness this app applies
    everywhere else free text flows through it (NFC normalization, BOM
    stripping, Unicode-aware regexes across markup.py/render.py/
    callout.py/blockref.py) and is a real, not hypothetical, gap for this
    specific deployment (a Korean team, per the futureworklab.co.kr
    domain) -- found auditing this in round 15.

    The standard WSGI/ASGI recovery: re-encode the Latin-1-decoded string
    back to the raw bytes the client actually sent, then decode THOSE as
    UTF-8. If that round-trip fails (`UnicodeDecodeError` -- the value
    wasn't UTF-8 bytes to begin with, e.g. a client that genuinely sent
    plain ASCII, which round-trips as a no-op, or a client that
    deliberately sent real Latin-1 text), the original Latin-1-decoded
    string is kept as-is: that WAS the correct interpretation for it, and
    there's nothing to recover.
    """
    try:
        return value.encode("latin-1").decode("utf-8")
    except UnicodeDecodeError:
        return value


async def get_author(
    settings: Annotated[Settings, Depends(get_settings)],
    x_wiki_author: Annotated[
        str | None,
        Header(
            description=(
                "Acting author for this write, displayed on every page-list/history/"
                "recent-changes/graph screen. Enforced at up to 200 characters -- NOT declared "
                "as a literal OpenAPI maxLength here, since the cap is measured AFTER recovering "
                "Latin-1/UTF-8 mojibake in the function body, not on the raw header value FastAPI/"
                "Pydantic would otherwise validate before that recovery runs (see get_author()'s "
                "own docstring for the full reasoning) -- exceeding it returns 422. Absent, or "
                'present but empty, falls back to WIKI_DEFAULT_AUTHOR ("anonymous" unless set).'
            ),
        ),
    ] = None,
) -> str:
    """Resolves the acting author for a write from an `X-Wiki-Author` header.

    POC-scope only — there is no real authentication yet. Tracked as an open
    question on GPC-188; swap this dependency out once that's decided.

    200-character cap: this header used to have no length limit at all,
    unlike `PageWriteRequest.message` (schemas.py, capped at 2000) --
    despite both ending up in the exact same `rcs.commit(..., author=author,
    log=message)` call (storage/local.py's write_page) and being displayed
    identically thereafter on every page-list/history/recent-changes/graph
    screen (found auditing this). 200 rather than message's 2000: an
    author name is a name, not free-form prose -- there's no legitimate
    reason for it to run anywhere near as long as a commit message, and a
    tighter cap gives the same "an unbounded value from a client can't blow
    up storage/rendering" protection with more headroom to also read as
    obviously-wrong-input long before hitting the ceiling.

    Checked manually, in the function body, AFTER `_fix_latin1_mojibake` --
    not via `Header(max_length=200)`, the way this originally shipped: that
    declarative constraint is enforced by FastAPI/Pydantic BEFORE this
    function body ever runs, i.e. before the mojibake recovery gets a
    chance to run at all -- so it measured the wrong string. Starlette
    decodes header values as Latin-1, and a client sending a non-ASCII
    name as raw UTF-8 bytes (curl, Python `requests`, etc. -- see
    `_fix_latin1_mojibake`'s own docstring) has each UTF-8 BYTE turn into
    one Latin-1 character before any validation runs -- for 3-byte-per-
    character scripts (Korean, Japanese, Chinese -- notably this exact
    deployment's own demographic, per the futureworklab.co.kr domain), the
    effective usable length under a byte-counting `max_length=200` was
    only ~66 real characters, not 200, and the resulting 422's own message
    ("String should have at most 200 characters") was actively misleading
    about which string it meant (found auditing this in round 16: a
    perfectly reasonable 70-character Korean name was wrongly rejected,
    while a 60-character one -- whose Latin-1-mojibake length just barely
    stayed under 200 -- was wrongly *accepted* only by coincidence of
    which specific length it happened to be). Measuring `len(author)`
    after recovery checks the client's real, intended name length instead.

    This move away from `Header(max_length=200)` had a real side effect,
    though (found auditing this in round 28): the generated OpenAPI schema
    for this header parameter lost every trace of the constraint -- no
    `maxLength`, no mention of the cap at all. (At the time this was
    written, `PageWriteRequest.message` still declared its own cap via a
    bare `Field(max_length=2000)`, so this docstring used to point at that
    as the example of what schema fidelity should look like -- round 31
    found `message`'s cap had the exact same UTF-8-bytes-vs-code-points
    bug this docstring already describes for `author`, and fixing it the
    same way `content` was fixed in round 26 -- a manual byte-counting
    field_validator instead of a declarative `max_length` -- means
    `message` now has the identical "no literal `maxLength` in the spec"
    gap this header has. Both now rely on their `description=` text to
    surface the cap instead; see schemas.py's `PageWriteRequest.message`.)
    The `description=` on the `Header(...)` annotation above restores
    that -- a generated client (openapi-generator, orval, etc.) can at
    least discover the cap from the spec's own text, even though it can't
    be expressed as a literal `maxLength` for the same reason described
    above.
    """
    # Falsy, not `if x_wiki_author is None`: preserves the
    # original fallback semantics for an empty-but-present header value
    # (`X-Wiki-Author:` with nothing after it) too, not just a genuinely
    # absent one.
    if not x_wiki_author:
        return settings.default_author
    author = _fix_latin1_mojibake(x_wiki_author)
    if len(author) > 200:
        raise HTTPException(status_code=422, detail="X-Wiki-Author header must be at most 200 characters")
    # Same `_has_control_character()` check (config.py) `Settings` already
    # applies to `root`/`history_dirname` -- found auditing this in round
    # 41. This value flows into the exact same `rcs.commit(..., author=
    # author, ...)` call those two do, durably persisted verbatim into the
    # page's `.srcs` history (the underlying SimpleRCS codec only escapes
    # the block-quoting `@` character, nothing else -- confirmed directly),
    # and echoed back verbatim in every `PageRead`/`HistoryEntryRead`
    # JSON response's `author` field. HTTP structurally can't carry an
    # embedded newline in a single header VALUE (h11's own grammar
    # excludes all whitespace from a field-vchar, not just NUL), but other
    # C0 control bytes -- notably ESC (0x1B), the trigger for ANSI/
    # terminal escape sequences -- aren't whitespace and sail straight
    # through unfiltered (verified directly against h11's own compiled
    # grammar). `storage/local.py`'s own module docstring repeatedly
    # frames the `.srcs` tree as "friendly to being opened directly in an
    # editor" -- a real admin `cat`/`less`/`tail` workflow, and any CLI
    # client piping this API's own JSON to a terminal -- so an
    # unauthenticated client (no auth exists in this POC) embedding a raw
    # escape sequence in `author` durably poisons that inspection path
    # forever (there is no way to retroactively edit committed history).
    if _has_control_character(author):
        raise HTTPException(status_code=422, detail="X-Wiki-Author header must not contain control characters")
    return author
