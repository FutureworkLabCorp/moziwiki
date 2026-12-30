"""`/assets/{path}` — read-only serving and previewing of wiki-embedded attachments.

Images, PDFs, video, audio and Office files: the exact set `![[embed]]` syntax
promises to render, shared with the renderer as `markup.EMBEDDABLE_EXTENSIONS`
rather than restated here (docs/SPEC.md §4.10 D5). Anything outside it is a 404
— serving a file this app cannot show would make this a general download
endpoint, which is a different decision from embedding and not one that has
been taken.

`.xlsx`/`.docx` joined that set on 2026-08-26 and did NOT weaken the rule, for
the reason D5's amendment records: "can this app show it" was always the test,
and the answer became yes when `moziwiki/office.py` learned to read them. What
shows them is `GET /assets/{path}/preview` below — a server-rendered HTML
fragment, built by a Jinja macro out of plain data, that the page's dialog
fetches. `.xls`/`.doc` stay a 404 precisely because nothing here can read them.

Office files, and only Office files, are served with `Content-Disposition:
attachment`. The other four kinds must NOT get it: an `<img>`/`<video>`/
`<object>` embed renders the response inline and `attachment` is exactly the
header that stops it, so adding it "for consistency" would blank every image
in the wiki.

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
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response

from moziwiki import office
from moziwiki.config import Settings, get_settings
from moziwiki.dependencies import get_author, get_storage
from moziwiki.render import EMBEDDABLE_EXTENSIONS, OFFICE_EXTENSIONS
from moziwiki.schemas import AssetUploadRead, ErrorDetail
from moziwiki.storage.base import WikiStorage
from moziwiki.storage.exceptions import (
    InvalidPagePathError,
    StorageAccessError,
    StorageMisconfiguredError,
)
from moziwiki.storage.local import LocalFileStorage
from moziwiki.templating import html_response

# `responses={422: {"model": ErrorDetail}}` -- same fix and reasoning as
# routers/pages.py's identical router-level override (found auditing this
# in round 23) -- see ErrorDetail's own docstring (schemas.py).
router = APIRouter(tags=["assets"], responses={422: {"model": ErrorDetail}})

# The `{"model": ErrorDetail}` entry above, spelled out as a literal
# `application/json` content block. Only the `/preview` route needs it -- see
# the comment on that route for why a `model` key cannot be used there.
_JSON_ERROR_RESPONSE = {
    "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{ErrorDetail.__name__}"}}},
}

# Reuses EMBEDDABLE_EXTENSIONS rather than a second, independently maintained
# list: that's the exact set `![[embed]]` syntax already promises to render,
# so this route's allowlist cannot silently drift from what the renderer
# offers. Serving a superset would mean handing out files no page can show;
# serving a subset means a page renders an element pointing at a 404.
_ALLOWED_EXTENSIONS = frozenset(EMBEDDABLE_EXTENSIONS)

#: How much of an upload is read per iteration while its size is checked.
#: 64 KiB is the size of the read, not a bound on anything -- the bound is
#: `Settings.max_upload_bytes`, and this only decides how far past it a
#: request can get before being told (at most one chunk).
_UPLOAD_CHUNK_BYTES = 64 * 1024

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

# The two Office types are NOT overridden, and that is checked rather than
# assumed: `mimetypes` carries both in its own built-in table (verified with
# `mimetypes.init([])`, i.e. with every system mapping file ignored), so a
# container with no `/etc/mime.types` still answers
# `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`. The
# audio entries above exist because that check FAILED for three of them --
# the rule is "check, then override only what is wrong", not "override
# everything new".

_OFFICE_SUFFIXES = frozenset(OFFICE_EXTENSIONS)


def _content_disposition(name: str) -> str:
    """`Content-Disposition: attachment` naming `name`, RFC 6266/5987-encoded.

    `filename*=UTF-8''` rather than a plain `filename=`: attachment names in
    this wiki are ordinary Vault filenames, which are substantially Korean
    (docs/SPEC.md §9.2) and a bare `filename=` is US-ASCII-only per RFC 6266
    §4.1. The percent-encoding is also what makes this header injection-proof
    -- `quote()` encodes CR and LF, so a filename containing a newline cannot
    start a header line of its own. That is not theoretical here: page and
    attachment paths in this app are near-unrestricted in which characters
    they may contain (see `LocalFileStorage._normalize_rel_path`), which is
    the same property `json_for_script()` exists for on the script side.
    """
    return f"attachment; filename*=UTF-8''{quote(name, safe='')}"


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

    `OverflowError` is in that tuple because on CPython 3.13.0-3.13.14
    (the repo's own venv is 3.13.5; `pyproject.toml` allows anything
    `>=3.13`) `parsedate_to_datetime()` builds its `datetime` with no
    guard of its own, so a year or a timezone offset that overflows the
    C int escapes as a bare `OverflowError` -- NOT the `ValueError`
    3.13.15+ re-raises it as. `If-Modified-Since: Thu, 01 Jan
    999999999999 00:00:00 GMT` (and `... +99999999999999999999`) turned
    every asset URL into a 500 on those interpreters. The paragraph above
    is written as a property of THIS function, so it has to hold on every
    interpreter this project supports, not just the newest one.
    """
    try:
        since = parsedate_to_datetime(if_modified_since)
    except (TypeError, ValueError, OverflowError):
        return False
    if since.tzinfo is None:
        # Legacy (pre-RFC-7231, e.g. asctime-style) HTTP-date formats
        # `parsedate_to_datetime` still accepts have no explicit timezone
        # -- RFC 7231 §7.1.1.1 requires GMT, so a naive result IS already
        # GMT/UTC, just missing the tzinfo Python needs to compare it
        # against an aware datetime below.
        #
        # `.replace()` is correct here and WRONG one branch over, which is
        # why the condition is a guard and not a normalization applied to
        # everything: it relabels rather than converts, so an aware value
        # carrying a real offset (`+0900`, which `parsedate_to_datetime`
        # returns as UTC+09:00) would be moved by that offset. Until round
        # 52 the whole branch was untested -- inverting `is None` to
        # `is not None` survived the entire suite, because the only value
        # any test sent was a `GMT` date, for which the branch is a no-op
        # either way. Inverted it 500s the legacy format (`TypeError: can't
        # compare offset-naive and offset-aware datetimes`) and shifts the
        # offset format. Both shapes are now driven by
        # `test_a_legacy_or_offset_if_modified_since_is_answered_correctly`
        # (tests/test_main.py).
        since = since.replace(tzinfo=UTC)
    return datetime.fromtimestamp(int(mtime), tz=UTC) <= since


def _resolved_office_path(path: str, storage: WikiStorage):
    """The on-disk path for a previewable attachment, or an `HTTPException`.

    Shares `get_asset()`'s answers rather than inventing new ones: 501 for a
    storage backend that has no filesystem, and 404 for missing, unreadable,
    non-regular, or not-a-previewable-extension -- the same refusal to hand
    out an existence oracle that route's own comment argues for. A caller who
    can already tell the difference by asking for the file itself gains
    nothing from a sharper answer here.
    """
    if not isinstance(storage, LocalFileStorage):
        raise HTTPException(status_code=501, detail="Asset serving isn't supported by the active storage backend")
    file_path = storage.resolve_readable_path(path)
    try:
        is_file = stat_module.S_ISREG(file_path.stat().st_mode)
    except OSError:
        is_file = False
    if not is_file or file_path.suffix.lower() not in _OFFICE_SUFFIXES:
        raise HTTPException(status_code=404, detail=f"Asset not found: {path!r}")
    return file_path


# Registered BEFORE the bare `/assets/{path:path}` route below, and the order
# is load-bearing: Starlette matches in registration order, and the greedy
# `{path:path}` would otherwise swallow `.../preview` as part of the filename.
# routers/views.py's module docstring records the same rule for the same
# reason -- suffix routes before the greedy bare route.
# Declared before the two greedy `{path:path}` GETs below for the same reason
# they are ordered among themselves -- and unlike them this one is a
# COLLECTION, not a member: an upload has no path yet, since where it lands is
# exactly what this route decides (see `store_asset`, which never overwrites).
@router.post(
    "/assets",
    status_code=201,
    responses={
        403: {"model": ErrorDetail, "description": "Uploads are disabled for this deployment."},
        413: {"model": ErrorDetail, "description": "The file is larger than the configured cap."},
        415: {"model": ErrorDetail, "description": "This app cannot display that kind of file."},
    },
)
async def upload_asset(
    storage: Annotated[WikiStorage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
    file: Annotated[UploadFile, File(description="The attachment to store.")],
    author: Annotated[str, Depends(get_author)],
) -> AssetUploadRead:
    """Stores an uploaded attachment under `attachments/` and says how to embed it.

    **This reverses docs/SPEC.md §4.10 D11**, which said v1 would have no
    upload. See `Settings.allow_upload` for the argument, including why the
    comparison that changed is `PUT /pages/{path}` having been anonymous all
    along -- and why the risk that was genuinely new (D10: an attachment has
    no history, so an overwrite is destruction) is designed out in
    `store_asset()` rather than accepted.

    Three bounds, in the order a hostile request meets them:

    * the deployment's own switch, first, so a wiki that does not want an
      anonymous byte sink never reaches the rest of this;
    * the extension, against the SERVING allowlist -- the same
      `EMBEDDABLE_EXTENSIONS` object `_ALLOWED_EXTENSIONS` is built from, so
      this route cannot accept a file the other two routes would then refuse
      to serve. That symmetry is the point: storing a `.zip` here would put a
      permanent 404 in the vault, and D5's amendment is explicit that "can
      this app show it" is the test;
    * the size, read as it streams rather than after the fact.

    The size check is a LOOP over chunks, not `len(await file.read())`, and
    that is the difference between a bound and a comment: reading the part
    whole means the process has already held the whole thing by the time
    anything can object, which for an unauthenticated endpoint is the
    failure being guarded against. Starlette has already spilled the part to
    a temporary file on disk by then either way, so this bounds what is read
    back into memory and what is written into the vault.
    """
    if not settings.allow_upload:
        # 403, not 404: the route exists and the refusal is policy, which is
        # what an operator needs to see in a log to know the switch is doing
        # its job rather than that a client is calling something misspelled.
        raise HTTPException(
            status_code=403,
            detail="Uploads are disabled for this wiki (WIKI_ALLOW_UPLOAD).",
        )
    if not isinstance(storage, LocalFileStorage):
        raise HTTPException(status_code=501, detail="this storage backend cannot store attachments")

    filename = file.filename or ""
    suffix = Path(filename).suffix.lower()
    if suffix not in _ALLOWED_EXTENSIONS:
        # Named in the message, sorted, because "unsupported file type" sends
        # the reader to the source to find out what IS supported.
        allowed = " ".join(sorted(_ALLOWED_EXTENSIONS))
        raise HTTPException(
            status_code=415,
            detail=f"this wiki cannot display '{suffix or filename}' files. Accepted: {allowed}",
        )

    cap = settings.max_upload_bytes
    chunks: list[bytes] = []
    size = 0
    while chunk := await file.read(_UPLOAD_CHUNK_BYTES):
        size += len(chunk)
        if size > cap:
            # Nothing has been written to the vault at this point -- the
            # store happens below, after the whole part has been accepted --
            # so abandoning here leaves no partial file to clean up.
            raise HTTPException(
                status_code=413,
                detail=f"'{filename}' is larger than the {cap} byte upload cap for this wiki.",
            )
        chunks.append(chunk)

    try:
        stored = storage.store_asset(filename, b"".join(chunks), author=author)
    except InvalidPagePathError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (StorageAccessError, StorageMisconfiguredError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    # The shortest embed that RESOLVES, decided here rather than by the
    # client: `render.py` indexes path suffixes, so a bare basename is a
    # valid target only while exactly one attachment carries it -- and D4
    # refuses to guess when two do, which would leave the caller holding
    # markdown that renders as a broken embed. Asking the vault is the only
    # way to know, and this route has just changed the answer.
    name = stored.rpartition("/")[2]
    try:
        twins = sum(1 for path in storage.list_asset_paths() if path.rpartition("/")[2] == name)
    except (StorageAccessError, StorageMisconfiguredError):
        # The file is stored; failing the response now would tell the caller
        # the upload did not happen. The full path always resolves.
        twins = 2
    return AssetUploadRead(
        path=stored,
        embed=f"![[{name if twins == 1 else stored}]]",
        renamed=name != filename,
    )


@router.get(
    "/assets/{path:path}/preview",
    # An HTML FRAGMENT, not a page: no `<html>`, no shell, no sidebar. It is
    # fetched by the dialog in `view_page.html` and inserted into it, so a
    # full document would nest one inside another.
    response_class=HTMLResponse,
    # Both error entries hand-write `content` and carry NO `model` key --
    # found auditing this in round 49. FastAPI applies a route's
    # `response_class.media_type` to EVERY response it builds a schema for
    # from a `model`, not just the 200 (`fastapi/openapi/utils.py`:
    # `media_type = route_response_media_type or "application/json"`), so on
    # the one route in this app whose response class is not JSON, the
    # perfectly correct `{"model": ErrorDetail}` published `ErrorDetail`
    # under a `text/html` content key for 404 and for the router-level 422.
    # The bodies really sent are `HTTPException` -> `errors.
    # _handle_http_exception` -> `JSONResponse`, i.e. `application/json`, so
    # the shipped contract and the shipped response disagreed on the media
    # type -- exactly the codegen-breaking gap `ErrorDetail`'s own docstring
    # (schemas.py) says it exists to close, on the newest of the three
    # routers it names. The sibling `GET /assets/{path:path}` is unaffected:
    # `FileResponse.media_type` is None, so its errors already fall back to
    # `application/json`. Dropping `model` is what keeps the `text/html`
    # entry from being added alongside; the `$ref` is built from the class so
    # it cannot be typo'd, and `test_preview_documents_its_error_bodies_as_
    # json_because_that_is_what_it_sends` fails if it ever dangles.
    #
    # `400` joined them in round 50: `resolve_readable_path()` raises
    # `InvalidPagePathError` here exactly as it does on the sibling route
    # (`GET /assets/../etc/x.docx/preview` -> 400 `{"detail": "Invalid page
    # path ..."}`), and the app-wide handler in `errors.py` turns it into
    # the same JSON shape. Same media-type reasoning as 404 and 422, so it
    # gets the same literal block rather than a `model` key.
    responses={400: _JSON_ERROR_RESPONSE, 404: _JSON_ERROR_RESPONSE, 422: _JSON_ERROR_RESPONSE},
)
def preview_asset(path: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    """The readable contents of one `.xlsx`/`.docx`, as an HTML fragment.

    **Always 200 when the file exists**, even when it cannot be read. A
    corrupt workbook, a `.docx` that is really a text file, one that declares
    a DTD -- each answers a panel that says so, because the fragment IS the
    answer to "what can this wiki show you about this file", and "nothing, and
    here is why" is a complete answer. The status code describes the HTTP
    transaction, which succeeded. Making it a 4xx would push the reader-facing
    sentence into an error body the dialog would then have to re-render, for
    no gain to anyone: the download button lives in the dialog shell and is
    already there either way (`render.py`'s Office branch, and the shell in
    `view_page.html`), which is what makes "the download works even when the
    preview cannot" a property of the markup rather than of this handler
    getting its error path right.

    That is the same shape `render.py` chose for a broken recording -- "a
    silently empty gap is indistinguishable from content that simply isn't
    there" -- applied one layer up.

    Every failure inside `office.py` is an `OfficePreviewError`, so nothing
    here can reach moziwiki/errors.py's 500 handler on a malformed attachment.
    That matters more than it looks: this branch's own recent history includes
    stopping a 500 from handing out the server's filesystem layout, and a
    parse error over an attacker-supplied file is exactly how that class of
    leak gets reintroduced.

    This paragraph used to say "by construction", and that was the wrong word
    for what it was: an inventory of raising expressions, taken once, that had
    missed four (a heading style ending in a superscript digit, a `<v>1e999</v>`,
    a merge reference with 5,000 digits in it, a corrupt deflate stream -- each
    an unhandled exception straight out of this handler). They are fixed where
    they happen and tested there, and `office.preview()` now ends with a
    backstop that converts an unexpected exception type into the same panel, so
    the sentence above is a property of that function rather than of anyone's
    inventory staying complete.
    """
    file_path = _resolved_office_path(path, storage)
    unavailable = None
    preview = None
    try:
        preview = office.preview(file_path)
    except office.OfficePreviewError as exc:
        unavailable = str(exc)
    response = html_response("office_preview.html", preview=preview, unavailable=unavailable)
    # Set after rendering rather than passed in: `html_response()` forwards
    # every keyword to the TEMPLATE context, so a `headers=` argument would
    # have quietly become an unused template variable and shipped no header
    # at all. Same reasoning as the asset route's own `no-cache`: the Vault is
    # edited underneath this app (Obsidian, a sync daemon), so a
    # heuristically-fresh preview of a file that has since been replaced is
    # exactly the failure that guess produces.
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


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
    #
    # Round 50 found that sentence sitting on the one route that did not
    # follow it: `{304}` was the whole block, while this function raises
    # 404 twice (missing / not-allowlisted / unreadable), lets
    # `InvalidPagePathError` out as 400, and hands Starlette's
    # `FileResponse` the `Range` header, which answers 206, 416 or its own
    # plain-text 400. All five were driven and are listed here now.
    #
    # 400 and 416 carry NO `model`: this is the one route where a status
    # has two different body shapes -- an invalid path is `errors.py`'s
    # JSON `ErrorDetail`, a malformed `Range` is Starlette's own
    # `text/plain` "Range header: range must be requested" -- and a 416 is
    # sent with an empty body and a `Content-Range: bytes */<size>`.
    # Declaring one schema for either would publish a contract the route
    # breaks half the time, which is the failure this block exists to
    # avoid; a description-only entry says "reachable, shape varies",
    # which is true.
    responses={
        206: {"description": "Partial Content (a satisfiable `Range` request)."},
        304: {"description": "Not Modified (conditional GET via If-None-Match/If-Modified-Since)"},
        400: {
            "description": (
                "Invalid asset path (JSON `ErrorDetail`), or a malformed `Range` header "
                "(`text/plain`, from Starlette's own `FileResponse`)."
            )
        },
        # A plain `model` key here, not `_JSON_ERROR_RESPONSE`: that literal
        # block exists for `/preview` alone, whose `HTMLResponse` class would
        # otherwise file `ErrorDetail` under `text/html`. `FileResponse.
        # media_type` is None, so this route's errors already fall back to
        # `application/json` on their own -- see that route's own comment.
        404: {"model": ErrorDetail, "description": "No such readable, allowlisted asset."},
        416: {"description": "Range Not Satisfiable -- empty body, `Content-Range: bytes */<size>`."},
    },
)
def get_asset(path: str, request: Request, storage: Annotated[WikiStorage, Depends(get_storage)]) -> Response:
    if not isinstance(storage, LocalFileStorage):
        # Defensive, not just decorative: guards against a future non-local
        # WikiStorage implementation reaching this route without anyone
        # having updated it — see the module docstring.
        raise HTTPException(status_code=501, detail="Asset serving isn't supported by the active storage backend")

    # resolve_readable_path() can raise InvalidPagePathError; that's caught
    # by the app-wide handler registered in moziwiki/errors.py (-> 400), the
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
    # 404, not 403: a disallowed extension (or an inaccessible/missing path,
    # see above) is indistinguishable from "not found" to the client, same
    # as every other reason this route 404s -- a 403 would instead confirm
    # "there's a file here, you just can't have it", which is exactly the
    # kind of oracle worth not handing out for free.
    if (
        stat_result is None
        or not stat_module.S_ISREG(stat_result.st_mode)
        or file_path.suffix.lower() not in _ALLOWED_EXTENSIONS
    ):
        raise HTTPException(status_code=404, detail=f"Asset not found: {path!r}")
    # Office files only. Adding `attachment` to the other four kinds would
    # break every embed on the wiki: `attachment` is precisely the header that
    # tells a browser NOT to render the response where it was requested, and
    # an `<img>`/`<video>`/`<object>` embed is exactly that request. There is
    # nothing to render an `.xlsx` into, so for those it is the right answer
    # and the download button in the preview dialog depends on it.
    disposition = (
        {"Content-Disposition": _content_disposition(file_path.name)}
        if file_path.suffix.lower() in _OFFICE_SUFFIXES
        else {}
    )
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
            **disposition,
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
    #
    # `getlist`, NOT `get` -- found auditing this in round 49, and it is the
    # same gap `routers/pages.py`'s `_join_repeated_header` closed on the
    # write side in round 33. Starlette's `Headers.get()` walks the raw list
    # and returns the FIRST matching line, so the semantically identical
    # `1#entity-tag` list spelled as several `If-None-Match:` header LINES
    # (explicitly legal, RFC 7230 3.2.2: combining them is identical to one
    # comma-joined header, and any client library that appends rather than
    # joins produces it) lost every tag after the first. Measured against the
    # real app: `"stale", <current>` on one line answered 304, the same two
    # tags on two lines answered 200 and re-sent the whole file. Milder than
    # the write side's version (a missed 304, not a bypassed precondition),
    # but this route sends `Cache-Control: no-cache`, so every single reuse
    # revalidates and the miss is paid on every request rather than once.
    # Joined with "," here rather than calling pages.py's helper, for the
    # same reason `_if_none_match_matches` above is a local implementation.
    #
    # If-Modified-Since below stays `get()`: it is a single HTTP-date, not a
    # comma-separated list, so a second line of it is not a longer list --
    # it is a malformed request, and RFC 7232 3.3 gives no rule for merging
    # two of them.
    if_none_match_lines = request.headers.getlist("if-none-match")
    if if_none_match_lines:
        is_not_modified = _if_none_match_matches(",".join(if_none_match_lines), response.headers["etag"])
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
                # Repeated for the same reason the two security headers above
                # are: a 304 is a DELTA over a stored entry, and anything that
                # reads it as the complete header set (a proxy assembling its
                # own response, a client revalidating on a bare
                # If-Modified-Since with no prior entry) would otherwise see a
                # spreadsheet with no disposition at all -- and render it, or
                # try to.
                **disposition,
            },
        )
    return response
