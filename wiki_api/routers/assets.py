"""`/assets/{path}` — read-only static file serving for wiki-embedded attachments.

Images, PDFs, video and audio: the exact set `![[embed]]` syntax promises to
render, shared with the renderer as `markup.EMBEDDABLE_EXTENSIONS` rather than
restated here (docs/SPEC.md §4.10 D5). Anything outside it is a 404 — serving a
file this app cannot show would make this a general download endpoint, which is
a different decision from embedding and not one that has been taken.

No upload endpoint exists, and that is a decision rather than an omission
(§4.10 D11): files arrive in the vault the same way pages do — dropped in via
Finder/Explorer/Dropbox, or saved there by Obsidian — which is the same "it's a
real file on disk" philosophy pages themselves follow. A future upload endpoint
can reuse `LocalFileStorage.resolve_readable_path()`'s validation.

`resolve_readable_path()` only validates the *path* (traversal, control
characters, length) -- it deliberately has no extension/content-type
allowlist of its own, since assets.py is the one place in the app that
actually needs one (see `_ALLOWED_EXTENSIONS` below). Found auditing this:
without an extension check here, this route served *any* file under
WIKI_ROOT with a browser-guessed Content-Type and no Content-Disposition,
so a `.html`/`.svg` file landing under WIKI_ROOT by the exact same
"drop it in with Finder/Dropbox" workflow this docstring describes as
normal -- became a same-origin stored-XSS primitive the instant its
`/assets/...` URL was opened directly (not even through an `<img>` embed).
The route's own stated purpose ("static file serving for wiki-embedded
images") was never actually enforced by the code.
"""

import stat as stat_module
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response

from wiki_api.dependencies import get_storage
from wiki_api.render import EMBEDDABLE_EXTENSIONS
from wiki_api.schemas import ErrorDetail
from wiki_api.storage.base import WikiStorage
from wiki_api.storage.local import LocalFileStorage

# `responses={422: {"model": ErrorDetail}}` -- same fix and reasoning as
# routers/pages.py's identical router-level override (found auditing this
# in round 23) -- see ErrorDetail's own docstring (schemas.py).
router = APIRouter(tags=["assets"], responses={422: {"model": ErrorDetail}})

# Reuses EMBEDDABLE_EXTENSIONS rather than a second, independently maintained
# list: that's the exact set `![[embed]]` syntax already promises to render,
# so this route's allowlist cannot silently drift from what the renderer
# offers. Serving a superset would mean handing out files no page can show;
# serving a subset means a page renders an element pointing at a 404.
_ALLOWED_EXTENSIONS = frozenset(EMBEDDABLE_EXTENSIONS)

# Content-Type is normally left to `FileResponse`, which asks `mimetypes`.
# That is correct for every image, and WRONG for three of the audio formats
# this route started serving alongside them -- checked directly rather than
# assumed: `.m4a` guesses `audio/mp4a-latm` (a different container entirely),
# `.wav` guesses `audio/x-wav`, `.flac` guesses `audio/x-flac`.
#
# It matters here specifically because of `nosniff` below. That header is
# what stops a browser reinterpreting a served file as something more
# dangerous than its declared type -- and the same header makes the declared
# type BINDING, so a wrong one is not a cosmetic slip: the browser refuses to
# play the file rather than sniffing past the mistake. Nobody noticed while
# the allowlist was images-only, because `mimetypes` gets all seven right.
_MEDIA_TYPE_OVERRIDES = {
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
}


def _if_none_match_matches(if_none_match: str, etag: str) -> bool:
    """RFC 7232 §3.2/§2.3.2: for a safe method (GET/HEAD -- the only
    methods this route ever serves), `If-None-Match` uses the WEAK
    comparison function -- true if `etag` (the asset's own CURRENT
    entity-tag, always a plain quoted string here, never weak-prefixed --
    see `FileResponse.set_stat_headers()`, starlette/responses.py, which
    never emits a `W/` prefix of its own) matches ANY of the
    comma-separated entity-tags in `if_none_match`, or if `if_none_match`
    is the literal wildcard `"*"` (RFC 7232 §3.2: "*" matches any current
    representation).

    A small, LOCAL, self-contained implementation -- not a reuse of
    `storage/local.py`'s own `_if_none_match_satisfied()`/`_unquote_etag()`
    (which already implement this exact RFC 7232 comparison logic, just
    for PAGE writes' own If-Match/If-None-Match preconditions) --
    deliberately: those are module-private (underscore-prefixed) to
    `storage/local.py`, and reaching into another module's private
    helpers from an unrelated concern (this route is about static FILE
    serving, not page storage at all -- see this module's own docstring)
    would be exactly the kind of fragile cross-module coupling this
    codebase's own privacy convention (`_`-prefixed = "module-internal,
    don't import elsewhere") exists to discourage. The actual comparison
    logic needed here is small enough that duplicating just the relevant
    subset locally is clearer than sharing.
    """
    if_none_match = if_none_match.strip()
    if if_none_match == "*":
        return True
    for part in if_none_match.split(","):
        candidate = part.strip().removeprefix("W/")
        if candidate == etag:
            return True
    return False


def _if_modified_since_matches(if_modified_since: str, mtime: float) -> bool:
    """RFC 7232 §3.3: `If-Modified-Since` is satisfied (i.e. the resource
    has NOT been modified, `304` is the correct response) when the
    asset's own last-modified time is NOT strictly after the header's own
    parsed date -- HTTP-dates only carry SECOND resolution (RFC 7231
    §7.1.1.1), so `mtime` is floored to whole seconds before comparing,
    matching the same precision the header value itself can ever express.

    Returns `False` (never satisfied -- i.e. falls through to an ordinary
    200) if the header fails to parse at all: a malformed `If-Modified-
    Since` from a client is the client's own problem, not something worth
    rejecting the request over when the correct, safe fallback (serve the
    file normally) costs nothing.
    """
    try:
        since = parsedate_to_datetime(if_modified_since)
    except (TypeError, ValueError):
        return False
    if since.tzinfo is None:
        # Legacy (pre-RFC-7231, e.g. asctime-style) HTTP-date formats
        # `parsedate_to_datetime` still accepts have no explicit timezone
        # -- RFC 7231 §7.1.1.1 requires GMT, so a naive result IS already
        # GMT/UTC, just missing the tzinfo Python needs to compare it
        # against an aware datetime below.
        since = since.replace(tzinfo=UTC)
    return datetime.fromtimestamp(int(mtime), tz=UTC) <= since


@router.get(
    "/assets/{path:path}",
    # response_class=FileResponse (not just the `-> FileResponse` return
    # annotation) is what lets FastAPI generate accurate OpenAPI for this
    # route: without it, FastAPI can't statically resolve a FileResponse's
    # media type at schema-generation time and falls back to the app
    # default (application/json, empty schema) for the documented 200 --
    # so the generated spec claimed this endpoint returns JSON when it
    # always actually returns binary image bytes (found auditing this).
    response_class=FileResponse,
    # `304` documented explicitly (round 44, alongside the conditional-GET
    # fix below) -- a real, reachable response shape this route didn't
    # used to be capable of producing at all, matching this codebase's
    # own established practice of keeping the generated spec accurate for
    # every genuinely reachable status code (round 23's ConflictErrorDetail,
    # round 29's ETag headers, etc.) rather than letting a real response
    # shape go undocumented. No body/model on this one at all -- RFC 7232
    # §4.1: a 304 MUST NOT carry a message body.
    responses={304: {"description": "Not Modified (conditional GET via If-None-Match/If-Modified-Since)"}},
)
def get_asset(path: str, request: Request, storage: Annotated[WikiStorage, Depends(get_storage)]) -> Response:
    if not isinstance(storage, LocalFileStorage):
        # Defensive, not just decorative: guards against a future non-local
        # WikiStorage implementation reaching this route without anyone
        # having updated it — see the module docstring.
        raise HTTPException(status_code=501, detail="Asset serving isn't supported by the active storage backend")

    # resolve_readable_path() can raise InvalidPagePathError; that's caught
    # by the app-wide handler registered in wiki_api/errors.py (-> 400), the
    # same as every other path-validation error in this API.
    file_path = storage.resolve_readable_path(path)
    try:
        stat_result = file_path.stat()
    except OSError:
        # Path.stat() (unlike Path.is_file(), which we used to call here)
        # raises for every failure mode instead of swallowing the
        # "doesn't exist"-shaped ones, so we do the swallowing ourselves and
        # fold EACCES/PermissionError (e.g. a containing directory under
        # WIKI_ROOT with restrictive permissions -- a realistic scenario for
        # a Dropbox/JuiceFS-synced or admin-locked-down subtree, see
        # storage/local.py's own module docstring on that use case) into the
        # same "not found" bucket as ENOENT below. Same "don't hand out an
        # existence oracle" reasoning the comment below already applies to a
        # disallowed extension (found auditing this in round 9).
        stat_result = None
    is_file = stat_result is not None and stat_module.S_ISREG(stat_result.st_mode)
    # 404, not 403: a disallowed extension (or an inaccessible/missing path,
    # see above) is indistinguishable from "not found" to the client, same
    # as every other reason this route 404s -- a 403 would instead confirm
    # "there's a file here, you just can't have it", which is exactly the
    # kind of oracle worth not handing out for free.
    if not is_file or file_path.suffix.lower() not in _ALLOWED_EXTENSIONS:
        raise HTTPException(status_code=404, detail=f"Asset not found: {path!r}")
    response = FileResponse(
        file_path,
        media_type=_MEDIA_TYPE_OVERRIDES.get(file_path.suffix.lower()),
        # Passing the stat_result we already have -- instead of leaving it
        # None and letting FileResponse.__call__() take its own, separate
        # os.stat() -- isn't just an optimization: FileResponse only takes
        # that second stat much later, at ASGI-send time, after this
        # request's full response-building/dependency/middleware pipeline
        # has already run. Left to do that, a file deleted (e.g. a
        # concurrent delete_page(), or a Dropbox/sync tool removing it) in
        # that whole intervening window turns into an uncaught
        # `RuntimeError` deep inside Starlette -- no route in this app
        # registers a handler for that, so it falls through to Starlette's
        # generic ServerErrorMiddleware and comes back as a bare
        # "Internal Server Error" text/plain 500, not this API's usual
        # {"detail": ...} JSON shape every other error uses (found auditing
        # this). Handing FileResponse the stat_result we *just* took removes
        # that second, much-later stat call entirely, collapsing the race
        # window down to the single unavoidable gap between our stat() above
        # and the file actually being opened for reading a few lines below
        # in Starlette -- the same irreducible TOCTOU every file-serving
        # system (nginx, Starlette's own StaticFiles) has, not something a
        # POC-scoped app can or should try to eliminate further.
        stat_result=stat_result,
        headers={
            # Belt-and-suspenders on top of the extension allowlist above,
            # not a substitute for it: nosniff stops a browser from
            # re-interpreting a served file as something more dangerous
            # than its declared Content-Type. "sandbox" additionally covers
            # the one allowed type that's still inherently risky even with
            # a correct Content-Type -- SVG is XML and can carry its own
            # <script> -- browsers don't execute that when an SVG is loaded
            # via <img src=...> (this app's only actual embed path, see
            # render.py's _make_embed_renderer), but they DO if the same
            # URL is opened as a top-level navigation or <iframe>/<object>,
            # which nothing stops a visitor from doing directly. A CSP
            # "sandbox" response header disables script execution (and
            # forms/popups/etc.) for exactly that top-level/framed case
            # without affecting normal <img> rendering at all -- the
            # standard mitigation for serving not-fully-trusted files
            # inline (used by GitHub/GitLab raw-file serving, among
            # others), and far cheaper than actually parsing and
            # sanitizing SVG content, which is real, disproportionate scope
            # for a POC.
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
            # Stated rather than left to the browser's own guess. With no
            # `Cache-Control` at all, a response carrying `Last-Modified`
            # falls into HEURISTIC freshness (RFC 9111 section 4.2.2) -- the
            # common implementation being ~10% of the file's age, so an
            # attachment untouched for a year is served from cache for weeks
            # without ever asking us. In a wiki whose whole premise is that
            # the Vault can be edited underneath the app at any moment
            # (Obsidian, a sync daemon -- see storage/local.py's docstring),
            # "replaced the diagram, the page still shows the old one, and
            # nothing says for how long" is exactly the failure that guess
            # produces.
            #
            # `no-cache` means "store it, but revalidate before every reuse"
            # -- NOT "don't cache". It is affordable precisely because the
            # conditional-GET handling below makes a revalidation a header
            # exchange and a 304 rather than a re-transfer. A short `max-age`
            # was the alternative and is rejected: it trades a bounded-but-
            # arbitrary staleness window for a round trip this route already
            # answers cheaply, and there is no correct number for it -- these
            # URLs are plain Vault paths, not content-addressed, so the same
            # URL legitimately means different bytes after an edit.
            "Cache-Control": "no-cache",
        },
    )
    # Conditional-GET (RFC 7232) -- found auditing this in round 44:
    # `FileResponse` (starlette/responses.py) COMPUTES and sets ETag/
    # Last-Modified/Accept-Ranges headers via `set_stat_headers()` (called
    # from its own `__init__` here, since we already pass `stat_result=`)
    # -- but confirmed directly reading Starlette's own `FileResponse.
    # __call__()` that it NEVER checks the INCOMING request's own
    # If-None-Match/If-Modified-Since headers at all (it only understands
    # `Range`/`If-Range`, for partial-content requests) -- every single
    # request re-transfers the whole file with a full `200`, even when
    # the client already has the exact current version cached and sent a
    # conditional header specifically to avoid that. Checked here, at the
    # ROUTE level, using the headers `response` ALREADY computed above --
    # not a second, independently-derived ETag/Last-Modified computation
    # that could drift out of sync with what `FileResponse` itself
    # actually sends.
    #
    # If-None-Match takes precedence over If-Modified-Since when BOTH are
    # present (RFC 7232 §6: "a recipient MUST ignore If-Modified-Since"
    # in that case) -- real browsers send both together on a normal
    # revalidation request, and the two could disagree (e.g. a file
    # rewritten with IDENTICAL bytes at a new mtime: same ETag content-
    # hash-equivalent by size+mtime... actually still a different mtime
    # changes the ETag too here, but the general RFC precedence rule
    # still applies regardless of whether THIS specific ETag algorithm
    # happens to move in lockstep with mtime or not).
    if_none_match = request.headers.get("if-none-match")
    if if_none_match is not None:
        is_not_modified = _if_none_match_matches(if_none_match, response.headers["etag"])
    else:
        if_modified_since = request.headers.get("if-modified-since")
        is_not_modified = if_modified_since is not None and _if_modified_since_matches(
            if_modified_since, stat_result.st_mtime
        )
    if is_not_modified:
        # A bare 304 carries no body and none of the entity headers that
        # only make sense with one (Content-Length/Content-Type) -- RFC
        # 7232 §4.1 -- but it MUST still repeat the validators
        # (ETag/Last-Modified) so a client that sent an If-Modified-Since-
        # only request (no ETag of its own yet) still learns the current
        # ETag to cache for its NEXT revalidation.
        return Response(
            status_code=304,
            headers={
                "ETag": response.headers["etag"],
                "Last-Modified": response.headers["last-modified"],
                # Repeated here even though a conforming HTTP cache would
                # keep them anyway: RFC 9111 section 4.3.4 says a 304 updates
                # the stored headers it carries and leaves the rest alone, so
                # a browser revalidating its own cached copy still holds the
                # nosniff/sandbox pair from the original 200. The exposure
                # this closes is therefore narrow, not zero -- anything that
                # reads a 304 as the response's complete header set rather
                # than as a delta over a stored entry (a proxy assembling its
                # own response, a client with no prior entry for this URL
                # that revalidated on a bare If-Modified-Since) would
                # otherwise see an SVG with no sandbox directive at all. Two
                # lines to keep the security headers a property of the ROUTE
                # instead of a property of the 200 path.
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
                "Cache-Control": "no-cache",
            },
        )
    return response
