"""`/pages` — page CRUD, history, versions, and diff.

Two things to keep in mind before touching this file:

1. Handlers are plain `def`, not `async def`. `WikiStorage` does blocking
   file I/O (SimpleRCS operates on real file handles), and FastAPI's
   documented way to host blocking code is a sync path operation function —
   FastAPI runs those in a threadpool automatically instead of blocking the
   event loop. See https://fastapi.tiangolo.com/async/#path-operation-functions.

2. Route registration order matters. `{path:path}` is a greedy converter
   that matches slashes, so `GET /pages/{path:path}` would happily also
   match `/pages/foo/history` if it were registered before the `/history`
   route — Starlette takes the first full (path + method) match it finds
   while scanning routes in registration order. The `/history`,
   `/versions/{version}`, and `/diff` routes are therefore declared *before*
   the bare `GET /pages/{path:path}` below; don't reorder them.

   Registration order alone isn't sufficient for `/versions/{version}`,
   though: unlike the literal `/history`/`/diff`/`/backlinks` suffixes
   (which a valid `*.md` page path can never end with), the default
   `{version}` segment matches any non-slash text — including one ending in
   `.md` — so it could still swallow a genuine page path containing a
   `versions/` segment (e.g. `notes/versions/1.0.md`) ahead of the bare
   route below. The custom `version` path converter registered below closes
   that gap by requiring `{version}` to actually look like a SimpleRCS
   version string.
"""

import logging
import re
from dataclasses import asdict
from typing import Annotated, NoReturn

from fastapi import APIRouter, Depends, Header, Query, Response

from wiki_api import (
    converters,
    markup,
)
from wiki_api.config import Settings, get_settings
from wiki_api.dependencies import get_author, get_storage
from wiki_api.schemas import (
    ConflictErrorDetail,
    DiffRead,
    ErrorDetail,
    HistoryEntryRead,
    MoveRead,
    MoveRequest,
    PageRead,
    PageSummary,
    PageWriteRequest,
)
from wiki_api.storage.base import PageContent, WikiStorage
from wiki_api.storage.exceptions import InvalidPagePathError, StorageAccessError, StorageMisconfiguredError

logger = logging.getLogger(__name__)

# `responses={422: {"model": ErrorDetail}}` -- overrides FastAPI's own
# default `HTTPValidationError` schema for this ONE status code, for every
# route on this router, without needing the identical override repeated on
# each one individually. See ErrorDetail's own docstring (schemas.py) for
# why the default schema was actively wrong here, not just incomplete.
router = APIRouter(prefix="/pages", tags=["pages"], responses={422: {"model": ErrorDetail}})

# Round 50 drove every route/method pair on this router and diffed the real
# status against the published spec: seven of the eight were short one or two
# reachable codes, while `routers/assets.py`'s own comment was telling readers
# that keeping the spec exhaustive is this codebase's practice. Two shapes
# account for all of them, so they are named once here rather than respelled
# per route.
#
# 400: every route with a `{path}` parameter can produce it --
# `_normalize_rel_path()` raises `InvalidPagePathError` for an empty, `.` or
# `..` segment and `errors.py`'s app-wide handler answers 400 `ErrorDetail`.
# `POST /{path}/move` can raise it for the DESTINATION too.
#
# 404: every route that has to find an existing page (or an existing version
# of one). `GET /{path}/backlinks` deliberately does not -- see its own
# comment -- and `GET ""` has no path parameter, so those two are the only
# routes here that keep the bare router-level block. Round 50's sweep said
# it "drove every route/method pair on this router and diffed the real
# status against the published spec" and then MISSED one: `DELETE /{path}`
# on a page that isn't there raises `PageNotFoundError` and answers 404,
# and its `responses=` block declared 400/412/428 only, so `app.openapi()`
# reported `['204','400','412','422','428']` against its sibling GET's
# `['200','400','404','422']`. Round 52 added it. Nothing had caught the
# miss because nothing PINNED the sweep's result, which is the durable
# half of the fix: `test_every_status_this_router_really_answers_is_in_the
# _published_spec` (tests/test_pages.py) drives a table of real requests
# through this router and fails on any status it OBSERVES that the
# generated spec does not declare. It is not a proof of exhaustiveness --
# no test can drive a status nobody thought to provoke -- but it turns
# "a round once diffed this" into something that re-runs.
_BAD_PATH_RESPONSE = {
    "model": ErrorDetail,
    "description": "The page path has an empty, `.` or `..` segment.",
}
_NO_SUCH_PAGE_RESPONSE = {"model": ErrorDetail, "description": "No such page."}
_NO_SUCH_PAGE_OR_VERSION_RESPONSE = {
    "model": ErrorDetail,
    "description": "No such page, or no such version of it.",
}

# Documents the `ETag` header `read_page`/`write_page` both set imperatively
# on the injected `Response` object (`response.headers["ETag"] = ...`
# below) -- found auditing this in round 29: FastAPI can only include a
# response header in the generated OpenAPI schema if it's declared
# statically via a route's own `responses={code: {"headers": {...}}}`,
# never one set at runtime like this; left undeclared, `app.openapi()`
# reported `headers: None` for every response entry on both routes despite
# this API's own comments describing If-Match/If-None-Match/ETag as the
# headline feature of exactly these two routes -- a genuine spec-accuracy
# gap for a documented, load-bearing feature, the same class of gap rounds
# 22-24 already closed for these same two routes' response BODY shapes
# (201, 412 `ConflictErrorDetail`, `ErrorDetail`). A client/codegen
# consumer (openapi-generator, orval, etc.) following only the generated
# spec had no way to discover an ETag is returned at all.
_ETAG_RESPONSE_HEADER = {
    "ETag": {
        "description": (
            "This page's current version as an RFC 7232 entity-tag (a quoted version string, "
            'e.g. `"1.1"`) -- pass it back as `If-Match` on a subsequent PUT/DELETE for '
            "optimistic-concurrency control."
        ),
        "schema": {"type": "string"},
    },
}

# `get_version`'s own declaration rather than a third reuse of the one
# above -- found auditing this in round 47. That description says "this
# page's CURRENT version ... pass it back as `If-Match` on a subsequent
# PUT/DELETE", which is exactly right for the two live-page routes and
# exactly wrong here: this route emits the entity-tag of the version that
# was ASKED FOR, so following the published instruction 412s for every
# version older than HEAD -- i.e. in the normal case, the only case a
# client fetches an old version for. The reuse published that sentence
# verbatim under `/pages/{path}/versions/{version}` in `app.openapi()`,
# so a codegen consumer read it as this route's contract.
_VERSION_ETAG_RESPONSE_HEADER = {
    "ETag": {
        "description": (
            "The REQUESTED version as an RFC 7232 entity-tag (a quoted version string, e.g. "
            '`"1.0"`) -- the version named in the path, NOT the page\'s current one. Compare it '
            "against the live page's own ETag to see whether that version is still current; a "
            "conditional PUT/DELETE (e.g. re-PUTting this content as a revert) needs the LIVE "
            "page's ETag, so sending this one back as `If-Match` fails with 412 whenever this "
            "version is no longer the current one."
        ),
        "schema": {"type": "string"},
    },
}


def _join_repeated_header(values: list[str] | None) -> str | None:
    """Collapses every repeated `If-Match`/`If-None-Match` header LINE a
    client sent into the single comma-joined string
    `storage/local.py`'s own `_if_match_satisfied`/`_if_none_match_satisfied`
    already know how to parse -- found auditing this in round 33.

    `if_match`/`if_none_match` used to be declared as a scalar
    `Annotated[str | None, Header()]`, which FastAPI resolves via
    Starlette's `Headers.get(name)` -- and that returns only the FIRST
    occurrence when a header name appears more than once on the wire,
    silently dropping the rest. Repeating a comma-separable header across
    multiple header lines is explicitly legal HTTP (RFC 7230 §3.2.2:
    combining them is semantically identical to one comma-joined header),
    and If-Match/If-None-Match are exactly this kind of list-valued
    header (RFC 7232 §3.1/§3.2, `1#entity-tag`) -- this module's own
    `_if_match_satisfied`/`_if_none_match_satisfied` already implement
    multi-tag matching for the comma-joined-on-one-line form, but that
    silently broke the moment the same semantic list arrived as separate
    repeated header fields instead: only the first tag was ever seen,
    which could wrongly 412 a real If-Match match (only the first,
    non-matching tag considered) or wrongly let an If-None-Match sail
    through unrejected (a later, real-matching tag never even reaching
    the check).

    Fixed by declaring `if_match`/`if_none_match` as `list[str] | None`
    instead -- FastAPI/Starlette then collects EVERY occurrence via
    `Headers.getlist(name)` rather than just the first -- and joining
    them here with `,`. This is safe and idempotent even when a single
    line was already itself comma-joined (the common case): re-splitting
    a comma-joined string on `,` and rejoining with `,` reproduces the
    same string, and `_unquote_etag`'s own `.strip()` already tolerates
    the extra whitespace a naive join can introduce around each part.
    """
    if not values:
        return None
    return ",".join(values)


# Matches a path ending in "/versions/<tail>", used only by
# `_clarify_error_for_malformed_version()` below to give a more helpful
# error when `<tail>` doesn't look like a real SimpleRCS version string --
# see that function's own docstring (round 36) for why this can't be
# fixed by adding another ROUTE instead.
_VERSIONS_TAIL_RE = re.compile(r"^(?P<page>.+)/versions/(?P<tail>[^/]+)$")
_VALID_VERSION_RE = re.compile(rf"^{converters.VersionConvertor.regex}$")


def _clarify_error_for_malformed_version(path: str, exc: InvalidPagePathError) -> NoReturn:
    """Re-raises `exc` with a clearer message when it looks like the
    client actually meant `GET /pages/{page}/versions/{version}` with a
    MALFORMED `{version}` (not a genuinely invalid page path) -- called
    from `read_page()`'s own `except InvalidPagePathError` below when
    `storage.read_page(path)` rejects a path for not ending in `.md`.

    Found auditing this in round 36: the dedicated `GET
    /{path:path}/versions/{version:version}` route above requires
    `{version}` to match SimpleRCS's own `N.N` format (`VersionConvertor`,
    `wiki_api/converters.py`) -- deliberately narrow, per this file's own
    routing-order docstring, so it can NEVER accidentally hijack a real
    page path containing a literal `versions/` segment (e.g.
    `notes/versions/1.0.md`). But that means any MALFORMED version --
    `"1.2.3"`, `"abc"`, `"-1.0"`, a typo, extra whitespace -- simply
    doesn't match that route at all, so Starlette falls through to this
    bare `GET /{path:path}` route instead, which treats the ENTIRE
    string (`"foo.md/versions/1.2.3"`) as a page path -- `InvalidPagePathError`
    for not ending in `.md`, an accurate but thoroughly unhelpful message
    that talks about `.md`-suffix rules with no relation to the client's
    actual mistake. A validly-formatted-but-nonexistent version (`GET
    .../versions/9.9`) correctly reaches the dedicated route and gets a
    clear 404 `"Version '9.9' not found"` -- this is the one class of
    "your version string is wrong" input that got a confusing, unrelated
    error instead.

    Deliberately does NOT add a second, more permissive route for this
    shape -- `{path:path}/versions/{version}` with a bare (unrestricted)
    `{version}` would be exactly as greedy as `{path:path}` itself, so it
    would just as happily (and WRONGLY) swallow `notes/versions/1.0.md`'s
    own `.md`-suffixed final segment as if IT were the version, reopening
    the identical hijacking risk `VersionConvertor` exists to prevent
    (see `test_page_path_containing_versions_segment_is_readable`).
    Enriching the error message here instead -- only ever reached AFTER
    `storage.read_page()` has already genuinely failed to find a real
    page at the literal path -- adds no such risk: a real nested page
    named `.../versions/1.0.md` still reads normally through this exact
    route, never reaching this function at all.
    """
    if "must end with .md" not in str(exc):
        raise exc
    m = _VERSIONS_TAIL_RE.match(path)
    if not m or _VALID_VERSION_RE.match(m.group("tail")):
        raise exc
    raise InvalidPagePathError(
        path,
        f"page paths must end with .md; if you intended to request a specific version, "
        f"{m.group('tail')!r} is not a valid version string (expected the form 'N.N', e.g. '1.0', or a commit hash)",
    ) from exc


def _page_read(storage: WikiStorage, page: PageContent) -> PageRead:
    """Builds the API response for a page, adding the `links` field.

    `links` is derived from raw content via `markup.extract_wikilinks` +
    `resolve_target_path` (see markup.py) rather than from the rendered
    HTML — this is the JSON API, not the HTML view (wiki_api/routers/views.py
    is where `render.render_page_html()` is actually called), so there's no
    HTML to derive it from here.

    Degrades `links` to `[]` on a `StorageAccessError`/`StorageMisconfiguredError`
    from `list_page_paths()`'s wiki-wide scan, rather than letting it fail
    the whole response -- found auditing this in round 25. `list_page_paths()`
    walks EVERY `.md` file under `WIKI_ROOT` (needed here purely to resolve
    THIS page's own wikilinks against the real page set) and is already
    hardened (rounds 11/13/18) to raise on an OSError encountered on ANY
    file during that scan, including one that has nothing to do with the
    page actually being read/written -- a permission blip on a completely
    unrelated page's directory, or a transient failure on a Dropbox/
    JuiceFS-synced subtree, both real, expected scenarios per this
    codebase's own comments elsewhere. For `read_page`/`get_version`
    (simple GETs), that used to turn a perfectly healthy page's response
    into an unrelated 500. For `write_page` specifically, it was worse:
    `storage.write_page()` had ALREADY durably committed the new content/
    history by the time this function runs, so the client received a
    500 -- indistinguishable from "the write never happened" -- for a
    write that, in fact, fully succeeded; a client trusting this API's
    own RFC 7232 If-Match/If-None-Match semantics for optimistic
    concurrency could retry with `If-None-Match: *` (assuming create
    didn't happen) and get a spurious 412 against the page it just
    created, or retry unconditionally and silently commit a duplicate
    history entry for content already saved. `links` is this project's
    own "computed on the fly, no persisted index, best-effort" data
    (§4.1/§4.3 of docs/SPEC.md) -- degrading it to an empty list on this
    specific failure keeps that same spirit, instead of let a best-effort
    field's own failure mode block the authoritative page data (content/
    version/ETag) this function's callers actually exist to return.
    """
    try:
        known_paths = storage.list_page_paths()
        # Built once, reused for every link this page contains -- not rebuilt
        # from scratch inside the comprehension below on every iteration (see
        # markup.build_target_index's own docstring for why that distinction
        # is a real O(P^2) performance bug this class of call site can hit).
        path_index = markup.build_target_index(known_paths)
        # Built once per call, same as `path_index` -- and, being a thunk,
        # it stays free unless some link actually fails filename
        # resolution. See markup.AliasIndex / WikiStorage.alias_index.
        alias_index = storage.alias_index()
        links = sorted(
            {
                resolved
                for link in markup.extract_wikilinks(page.content)
                if (resolved := markup.resolve_link(link, path_index, alias_index)) is not None
            },
        )
    except (StorageAccessError, StorageMisconfiguredError) as exc:
        logger.warning(
            "_page_read: failed to compute links for %r (wiki-wide scan hit an unrelated failure); "
            "degrading to an empty links list rather than failing this page's own response: %s",
            page.path,
            exc,
        )
        links = []
    return PageRead(**asdict(page), links=links)


@router.get("")
def list_pages(storage: Annotated[WikiStorage, Depends(get_storage)]) -> list[PageSummary]:
    return [PageSummary(**asdict(page)) for page in storage.list_pages()]


# -- suffixed routes: must come before the bare "/{path:path}" read below --


@router.get(
    "/{path:path}/history",
    responses={400: _BAD_PATH_RESPONSE, 404: _NO_SUCH_PAGE_RESPONSE},
)
def get_history(
    path: str,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    # ge=1: bare `int | None` would hand 0 and negatives straight to
    # LocalFileStorage.get_history's `entries = entries[:limit]` -- plain
    # Python slice semantics over a newest-first list, so limit=0 silently
    # means "empty history" (not "unlimited", which `[:0]` doesn't spell)
    # and a negative limit silently means "all but the OLDEST |limit|
    # entries" (`[:-1]` drops the oldest). Neither is a value a caller
    # could sensibly mean, so reject them with a normal 422 instead of
    # passing them through. This comment used to blame `SimpleRCS.log()`'s
    # own `if limit and len(history) >= limit: break` and predicted the
    # surprises that break produces ("unlimited" / "just the 1 most recent
    # entry") -- found auditing this in round 47: round 34 stopped passing
    # `limit` to `log()` at all, so the whole-chain corruption check could
    # run over the full log, and the slice below is the only thing `limit`
    # has touched since. `/recent-changes` (routers/wiki.py) describes the
    # same guard in the same slice terms.
    limit: Annotated[int | None, Query(ge=1)] = None,
) -> list[HistoryEntryRead]:
    return [HistoryEntryRead(**asdict(entry)) for entry in storage.get_history(path, limit=limit)]


@router.get(
    "/{path:path}/versions/{version:version}",
    responses={
        200: {"headers": _VERSION_ETAG_RESPONSE_HEADER},
        400: _BAD_PATH_RESPONSE,
        404: _NO_SUCH_PAGE_OR_VERSION_RESPONSE,
    },
)
def get_version(
    path: str,
    version: str,
    response: Response,
    storage: Annotated[WikiStorage, Depends(get_storage)],
) -> PageRead:
    # `response.headers["ETag"] = ...`, and the matching `responses=`
    # OpenAPI declaration above -- found auditing this in round 43. This
    # route returns the exact same `PageRead` shape (including its own
    # `version` field) as `read_page`/`write_page` just below, which both
    # already treat setting this header as a deliberate, load-bearing
    # feature (see `_ETAG_RESPONSE_HEADER`'s own docstring right above --
    # "the headline feature of exactly these two routes") -- but this
    # third sibling, reading one SPECIFIC historical version rather than
    # the live one, never set it at all, an inconsistency in a
    # response-shape/header contract this codebase otherwise treats as
    # first-class everywhere else. A client fetching a specific version
    # now gets that version's entity-tag in the response headers, where
    # its two live-page siblings already put one, rather than only inside
    # the body.
    #
    # What this ETag is NOT is the precondition for a revert -- found
    # auditing this in round 47, when round 43's comment here still
    # claimed it saved the separate live read for that case too. The
    # value is the requested HISTORICAL version, so a re-PUT carrying it
    # as `If-Match` 412s unless that version happens to still be HEAD;
    # reverting means reading the live page for its own ETag, exactly as
    # before. See `_VERSION_ETAG_RESPONSE_HEADER` above, which exists so
    # the published spec says that rather than the live routes' sentence.
    page = storage.get_version(path, version)
    response.headers["ETag"] = f'"{page.version}"'  # RFC 7232 entity-tag = quoted-string
    return _page_read(storage, page)


@router.get(
    "/{path:path}/diff",
    responses={400: _BAD_PATH_RESPONSE, 404: _NO_SUCH_PAGE_OR_VERSION_RESPONSE},
)
def diff_versions(
    path: str,
    a: str,
    b: str,
    storage: Annotated[WikiStorage, Depends(get_storage)],
) -> DiffRead:
    # A SINGLE `diff_versions()` call, not two separate storage calls --
    # found auditing this in round 42, completing a fix round 22 started
    # and round 41 already narrowed once. `canonical_path` (not the raw
    # `path` path-parameter) belongs in the response below for the same
    # reason every sibling endpoint (`read_page`/`write_page`/
    # `get_version`) already reports the RESOLVED, canonical identity for
    # a page reached through an internal-alias symlink (round 22; see
    # `storage/local.py`'s own module docstring on why this is an
    # ordinary, supported scenario, not an edge case) -- `diff_versions()`
    # used to return only a bare diff string with no path of its own, so
    # this route needed a SEPARATE `get_version(path, a)` call just to
    # learn it, and round 41 already found (and narrowed, not fully
    # closed) the resulting TOCTOU: two independent `_normalize_rel_path()`
    # resolutions, each under its OWN separate lock acquisition, could
    # still resolve to two DIFFERENT physical pages if an admin retargets
    # the alias (or plants a NEW symlink at the already-resolved canonical
    # location -- round 41's own reuse-the-canonical-path fix narrowed the
    # window to just this second, rarer shape, but never eliminated it).
    # `diff_versions()` was ALREADY computing its own resolved path
    # internally (as `rel_path`) and simply never surfacing it -- now it
    # does (see `Diff`, storage/base.py), so this route gets the
    # canonical path AND the diff text from the exact same call, under
    # the exact same single lock acquisition, closing the race completely
    # rather than narrowing it further.
    result = storage.diff_versions(path, a, b)
    return DiffRead(path=result.path, version_a=a, version_b=b, diff=result.diff)


@router.get("/{path:path}/backlinks", responses={400: _BAD_PATH_RESPONSE})
def get_backlinks(
    path: str,
    storage: Annotated[WikiStorage, Depends(get_storage)],
) -> list[str]:
    # Unlike the other suffixed routes, this doesn't require the page to
    # already exist -- a not-yet-created page can still legitimately have
    # backlinks (other pages linking to it, styled as "new" links; see
    # render.py's wikilink-new class), so no PageNotFoundError here.
    return storage.get_backlinks(path)


# -- bare page routes -------------------------------------------------------


@router.post(
    "/{path:path}/move",
    responses={
        400: _BAD_PATH_RESPONSE
        | {"description": "The SOURCE or the DESTINATION path has an empty, `.` or `..` segment."},
        404: _NO_SUCH_PAGE_RESPONSE,
        409: {
            "model": ErrorDetail,
            "description": (
                "The destination is unavailable, in one of THREE ways. (1) A live page is "
                "already there. (2) A DELETED page's history still lives there -- it has no "
                "live file, so `GET` 404s on that path and the name looks free, but moving "
                "onto it would destroy that page's past. (3) The path itself is free, but a "
                "DIFFERENT name in that directory -- the page's own, or one of its parent "
                "folders' -- differs from it only in Unicode composition, so the two render "
                "identically and no `[[wikilink]]` could tell them apart. Cases 1-2 are "
                "`DestinationExistsError`, case 3 `CompositionTwinError`; the message says "
                "which, and case 3 names the Unicode normal form the existing name is stored "
                "in, since that is the only thing that distinguishes them on screen. This "
                "description covered only the first two until round 47 added the third."
            ),
        },
        412: {"model": ConflictErrorDetail, "description": "The If-Match precondition on the SOURCE page failed."},
    },
)
def move_page(
    path: str,
    body: MoveRequest,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    author: Annotated[str, Depends(get_author)],
    if_match: Annotated[
        list[str] | None,
        Header(
            description=(
                "RFC 7232 precondition applied to the SOURCE page's current version -- so a "
                "caller can decline to move a page that changed since they read it. Evaluated "
                "before any out-of-band content at the source is captured, i.e. against the "
                "version you actually saw."
            ),
        ),
    ] = None,
) -> MoveRead:
    """Renames or moves a page, carrying its version history with it.

    A page's history belongs to the page, not to the path it sits at, so
    the whole history moves and the version numbering continues. The old
    path keeps a `[moved to ...]` tombstone: `GET` there still reports the
    page as gone, but anyone arriving from an old link or bookmark can see
    where it went instead of finding a hole.

    POST rather than a WebDAV-style `MOVE`, and a body rather than a
    header, because this is not a pure relocation: `rewrite_links` makes it
    edit OTHER pages too, which is a request parameter with real
    consequences and belongs somewhere a reader of the request can see it.

    Deliberately NOT gated by `WIKI_REQUIRE_WRITE_PRECONDITIONS`. That
    setting exists to stop a write from silently discarding content the
    caller never read; a move discards nothing -- it refuses outright
    rather than overwrite anything at the destination -- so requiring a
    precondition here would add a step that protects against nothing.
    `If-Match` is still honoured for callers who want it.
    """
    result = storage.move_page(
        path,
        body.to,
        author=author,
        if_match=_join_repeated_header(if_match),
        rewrite_links=body.rewrite_links,
    )
    return MoveRead(**asdict(result))


@router.get(
    "/{path:path}",
    responses={
        200: {"headers": _ETAG_RESPONSE_HEADER},
        400: _BAD_PATH_RESPONSE,
        404: _NO_SUCH_PAGE_RESPONSE,
    },
)
def read_page(
    path: str,
    response: Response,
    storage: Annotated[WikiStorage, Depends(get_storage)],
) -> PageRead:
    try:
        page = storage.read_page(path)
    except InvalidPagePathError as exc:
        # See `_clarify_error_for_malformed_version()`'s own docstring
        # (round 36) -- re-raises with a clearer message when this path
        # looks like a malformed `.../versions/{version}` request that
        # fell through the dedicated, strictly-typed version route above.
        _clarify_error_for_malformed_version(path, exc)
    response.headers["ETag"] = f'"{page.version}"'  # RFC 7232 entity-tag = quoted-string
    return _page_read(storage, page)


@router.put(
    "/{path:path}",
    # Documents the 201-on-create case for OpenAPI/codegen consumers --
    # without this, only the (also real) 200-on-update path is declared,
    # since FastAPI can only infer a single status from a bare `-> PageRead`
    # return annotation. The body shape is identical either way (see
    # `response.status_code = 200 if not page.created else 201` below, and
    # its own comment on why the flag comes from write_page() itself);
    # only the status code itself needed spelling out here (found auditing
    # this -- this line cited a `200 if existed else 201` that round 39
    # deleted along with the pre-check it read, corrected in round 47).
    #
    # 412 also added here (found auditing this in round 23): this route is
    # one of only two in the whole API built specifically around RFC 7232
    # conditional-request semantics (If-Match/If-None-Match), and routinely
    # returns 412 -- with its own richer ConflictErrorDetail body
    # (`expected_version`/`current_version`, fields no other response
    # shape in this API has) -- via wiki_api/errors.py's PageConflictError
    # handler. Undocumented, a client/codegen consumer following the
    # generated spec would have no indication this route can return the
    # very precondition-failure response its own headers exist to produce.
    # 400/404 are the other real, reachable outcomes here -- 409 was too
    # from round 47 on, and this sentence used to read as though 400/404
    # were the only ones left; see the 409 entry's own comment below for
    # why it earned a declaration where 400/404 did not -- both from the
    # path itself: a well-formed request to a path this app rejects
    # (`InvalidPagePathError`, e.g. no `.md` suffix) 400s, and one whose
    # `..` segments Starlette normalizes away before routing 404s. This
    # line used to add "or -- via PageEncodingError ... this route also
    # inherits the read side's own possible failures via
    # `storage.page_exists()` above"; found auditing this in round 47:
    # round 39 deleted that pre-check (see the `page.created` comment in
    # the handler for why), and the read `write_page()` does do instead --
    # capturing an out-of-band edit before overwriting it -- deliberately
    # SKIPS a non-UTF-8 live file rather than raising `PageEncodingError`
    # (see `_capture_out_of_band_edit`'s docstring). 412 is still the one
    # that's genuinely unique to this route's own advertised feature
    # (If-Match/If-None-Match) rather than generic path validation.
    #
    # What this comment used to conclude from that -- "Both are left
    # undocumented same as every other route in this file that can
    # 400/404 ... already implied by every route accepting a `{path:path}`
    # parameter" -- was revisited in round 50 and is no longer what the
    # file does. "Implied" is not something a generated client can read:
    # an openapi-generator/orval consumer builds its typed union from
    # `responses` alone, so an undeclared 400 arrives as a protocol
    # violation, not as a branch. And the claim did not hold across the
    # app either -- `routers/assets.py`'s own `304` comment states
    # exhaustiveness for "every genuinely reachable status code" as this
    # codebase's practice, and its `/preview` sibling already declared its
    # 404. Round 50 drove all ten short route/method pairs and closed
    # them; see `_BAD_PATH_RESPONSE` at the top of this module.
    responses={
        200: {"headers": _ETAG_RESPONSE_HEADER},
        400: _BAD_PATH_RESPONSE,
        201: {"model": PageRead, "description": "Page created", "headers": _ETAG_RESPONSE_HEADER},
        # 409 added in round 47's second pass, alongside the storage-layer
        # gate that produces it. It is NOT a precondition failure -- no
        # If-Match/If-None-Match value makes the write succeed, because the
        # collision is with a DIFFERENT path -- so a client/codegen consumer
        # that reads 412 as "retry with a fresh ETag" would loop forever on
        # it. Same undocumented-but-reachable gap round 23 closed for 412 on
        # this route, and it matters more here: 412's shape is at least
        # documented on the sibling routes, while this status had no entry
        # anywhere in the generated spec.
        #
        # This comment said "the only 409 this route can return" until round
        # 52, when `errors.py` gave `LiveFileChangedError` a 409 row of its
        # own and there were two. One OpenAPI entry can carry only one
        # description per status, so the text below names both causes rather
        # than a second row being invented for a status that already has
        # one. They differ in exactly the way a client cares about: the
        # composition twin is permanent (nothing the client can send fixes
        # it), the live-file collision is transient (re-read and decide
        # again). Both share the property this entry exists to advertise --
        # neither is a precondition failure.
        409: {
            "model": ErrorDetail,
            "description": (
                "A conflict the server found on its own. Neither cause is a precondition "
                "failure: no `If-Match`/`If-None-Match` value makes either succeed. (1) The page "
                "cannot be CREATED under this name because a different name already in that "
                "directory -- the page's own, or one of its parent folders' -- differs from it "
                "only in Unicode composition (e.g. precomposed `회의` vs. the same syllables "
                "decomposed into Jamo). The two render identically, in a listing and in a "
                "`[[wikilink]]`, so nothing could address either one. The message names the "
                "Unicode normal form the existing name is stored in -- the one thing that "
                "distinguishes them -- and never echoes that name, which would print as the "
                "caller's own. Updating a page that already exists is unaffected, so an "
                "already-twinned vault stays writable. (2) Another program saved this page on "
                "disk between the moment this request read it and the moment it was about to "
                "write, so the write was refused and that other change is still on disk -- your "
                "content was NOT written to the file. Unlike (1) this is transient: re-read the "
                "page and re-apply your edit."
            ),
        },
        412: {"model": ConflictErrorDetail, "description": "Precondition Failed (If-Match/If-None-Match)"},
        428: {
            "model": ErrorDetail,
            "description": (
                "Precondition Required (RFC 6585 §3) -- this page already exists and the request "
                "carried no If-Match/If-None-Match, so the write would have silently discarded "
                "whatever is currently there. Creating a page that does not exist is unaffected. "
                "Disabled by setting WIKI_REQUIRE_WRITE_PRECONDITIONS=false."
            ),
        },
    },
)
def write_page(
    path: str,
    body: PageWriteRequest,
    response: Response,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
    author: Annotated[str, Depends(get_author)],
    if_match: Annotated[
        list[str] | None,
        # "as returned by a prior GET/PUT/DELETE" until round 49, and DELETE
        # was the wrong third: `delete_page` below returns a bare
        # `Response(status_code=204)` with NO headers at all (its own comment
        # explains why), and its `responses=` block correctly declares no ETag
        # -- so this sentence, which ships verbatim in `app.openapi()`, told a
        # client to go and get a value from the one method that emits none.
        # Doubly unhelpful: after a successful DELETE the page is gone, so the
        # next write to that path is a CREATE, which wants If-None-Match
        # rather than this header. Same defect round 47 fixed one route over
        # -- see `_VERSION_ETAG_RESPONSE_HEADER` above.
        Header(
            description=(
                "RFC 7232 optimistic-concurrency precondition for UPDATING an existing page: "
                'either "*" (the page must currently exist, any version) or a quoted entity-tag '
                'matching this page\'s current `ETag` response header (e.g. `"1.1"`, as returned '
                "by a prior GET or PUT on the same path) -- rejected with 412 "
                "(`ConflictErrorDetail`) if the page's real current version doesn't match, "
                "protecting against silently overwriting a concurrent edit you never saw. Per "
                "RFC 7230 §3.2.2, this may be repeated as several `If-Match:` header lines "
                "instead of one comma-joined line -- both forms are accepted identically."
            ),
        ),
    ] = None,
    if_none_match: Annotated[
        list[str] | None,
        Header(
            # Corrected in round 39: this used to claim only "*" has any
            # effect here. Factually wrong -- `_if_none_match_satisfied()`
            # (storage/local.py) has implemented the FULL RFC 7232 §3.2
            # `1#entity-tag` grammar since round 13, not just the wildcard
            # form: `If-None-Match: "1.0"` against a page whose current
            # version really is "1.0" is rejected with 412 too, exactly
            # like If-Match's own (correctly documented) behavior --
            # confirmed live (`app.openapi()`'s generated schema carried
            # this same wrong text, misleading any client/codegen
            # consumer reading only the documented contract into believing
            # a specific-etag If-None-Match on this route is a no-op, when
            # it can silently turn an expected-success request into a 412
            # rejection).
            description=(
                "RFC 7232 optimistic-concurrency precondition for CREATING a page: either the "
                'wildcard `"*"` (meaning the page must NOT already exist at all) or a '
                "comma-separated list of one or more quoted entity-tags, rejected with 412 "
                "(`ConflictErrorDetail`) if the page's current version matches ANY of them "
                '(most commonly used as `"*"` for create-only semantics, but a specific tag is '
                "honored too -- e.g. to refuse creating over a version you've already seen and "
                "don't want to touch). Protects against silently overwriting existing content "
                "you intended to create fresh. Evaluated AFTER If-Match, per RFC 7232 §6, if "
                "both are somehow sent together. Per RFC 7230 §3.2.2, this may be repeated as "
                "several `If-None-Match:` header lines instead of one comma-joined line -- both "
                "forms are accepted identically."
            ),
        ),
    ] = None,
) -> PageRead:
    page = storage.write_page(
        path,
        body.content,
        author=author,
        message=body.message,
        if_match=_join_repeated_header(if_match),
        if_none_match=_join_repeated_header(if_none_match),
        # Policy lives here, at the HTTP layer, not in storage (which
        # defaults it off and stays a mechanism) -- this is the layer whose
        # clients are actually affected by it. See
        # Settings.require_write_preconditions.
        require_precondition=settings.require_write_preconditions,
    )
    # `page.created`, not a separate `storage.page_exists(path)` call made
    # BEFORE storage.write_page() (this route's own previous approach,
    # explicitly dismissed by its own comment as "cosmetic only... not a
    # concurrency check") -- found auditing this in round 39: that
    # dismissal understated the real effect. Two non-atomic calls means a
    # concurrent request can create the page in the WINDOW between the
    # pre-check and the actual write -- e.g. two clients racing an
    # unconditional PUT (no If-Match/If-None-Match, the normal default
    # this app's own Edit-and-Save button sends) to the same brand-new
    # path both observe "doesn't exist yet" and both report 201 Created,
    # even though the second one, in reality, silently overwrote the
    # first's freshly-created content -- misleading, not just cosmetic:
    # 201 is a real signal ("a new resource was created") a client
    # legitimately uses to decide whether it just clobbered someone else's
    # page. `page.created` is computed by write_page() itself, atomically,
    # under the SAME per-page lock it already needed for its own
    # precondition/version logic (see PageContent.created's own
    # docstring, storage/base.py) -- not a second, independently-racing
    # check.
    response.status_code = 200 if not page.created else 201
    response.headers["ETag"] = f'"{page.version}"'  # RFC 7232 entity-tag = quoted-string
    return _page_read(storage, page)


@router.delete(
    "/{path:path}",
    status_code=204,
    # 412 documented -- same reasoning as write_page (PUT)'s own identical
    # addition just above (found auditing this in round 23): DELETE is the
    # other route built around RFC 7232 If-Match semantics (round 19/21),
    # and routinely returns this same richer ConflictErrorDetail body.
    responses={
        400: _BAD_PATH_RESPONSE,
        # 404 added in round 52. `delete_page()` raises `PageNotFoundError`
        # for a page that isn't there and this route answered a real,
        # undeclared 404 -- the one route in this module's own "every route
        # that has to find an existing page" rule (see `_BAD_PATH_RESPONSE`
        # above) that was still missing it. `If-Match: *` on a missing page
        # 412s instead, which was already declared; the bare DELETE is the
        # shape that 404s.
        #
        # Round 56 narrowed what "isn't there" means here, and the sentence
        # above is no longer true in one state: a path whose live file is
        # gone but whose history is still there and does NOT already end in
        # a tombstone is now a 204, not a 404 -- that is the whole point of
        # `GET /external-changes`, which lists exactly those paths and used
        # to send callers to this route to be 404'd. This route's 404 now
        # means "there is no history here to record a deletion in" (no
        # `.srcs`, a `.srcs` with no commits, or a HEAD that is already
        # `[deleted]`/`[moved to ...]`), not "no live file".
        404: _NO_SUCH_PAGE_RESPONSE,
        # 409 added in round 52, together with the `LiveFileChangedError`
        # row in `errors.py`'s `_SIMPLE_DETAIL_HANDLERS`. Another program
        # (Obsidian, rsync, a sync client) saving this page between this
        # delete's capture of the live file and its `unlink()` makes the
        # delete refuse, so the out-of-band edit stays on disk. Like the
        # PUT's own 409 it is NOT a precondition failure -- no `If-Match`
        # value makes it succeed -- but unlike that one it IS transient:
        # the correct client response is to re-read the page and decide
        # again, not to give up.
        409: {
            "model": ErrorDetail,
            "description": (
                "Another program saved this page on disk between the moment this request read it "
                "and the moment it was about to remove it, so the delete was refused and that "
                "other change is still on disk. Not a precondition failure: no `If-Match` value "
                "makes it succeed. Re-read the page and decide again."
            ),
        },
        412: {
            "model": ConflictErrorDetail,
            "description": (
                "Precondition Failed (If-Match). Note the one case where the body looks "
                "self-contradictory and is correct: deleting a page whose live file is already "
                "gone -- the shape `GET /external-changes` reports -- fails EVERY If-Match, the "
                'wildcard `"*"` included, and reports the same version in `expected` and '
                '`current` (RFC 7232 §3.1: `"*"` means the resource currently has some '
                "representation, and this one has none, while the version peeked from its "
                "history is genuinely that number). Send no If-Match at all for those; the 428 "
                "below does not apply to them either."
            ),
        },
        428: {
            "model": ErrorDetail,
            "description": (
                "Precondition Required (RFC 6585 §3) -- this page exists and the request carried "
                "no If-Match, so the delete would have discarded content the caller never read. "
                "Disabled by setting WIKI_REQUIRE_WRITE_PRECONDITIONS=false. Only raised for a "
                "page with a LIVE file: a bare DELETE clearing an externally-removed page's "
                "history discards nothing unread, so it is not asked for a precondition it "
                "could not satisfy anyway."
            ),
        },
    },
)
def delete_page(
    path: str,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
    author: Annotated[str, Depends(get_author)],
    # write_page (PUT) above accepts If-Match/If-None-Match specifically
    # so a client can refuse to write over a version it hasn't seen --
    # DELETE had no such precondition at all until round 19 (found
    # auditing this: any DELETE unconditionally removed the current live
    # page, so a second editor's concurrent edit the deleting client never
    # saw could be silently discarded with zero protection). If-None-Match
    # isn't meaningful here the way it is for PUT (there's no "create-
    # only" concept for a delete), so only If-Match is added.
    if_match: Annotated[
        list[str] | None,
        Header(
            description=(
                'RFC 7232 optimistic-concurrency precondition: either "*" (the page must '
                "currently exist, any version) or a quoted entity-tag matching this page's "
                'current `ETag` response header (e.g. `"1.1"`) -- rejected with 412 '
                "(`ConflictErrorDetail`) if the page's real current version doesn't match, "
                "protecting against silently discarding a concurrent edit you never saw. Omitted "
                "entirely, the delete proceeds unconditionally against whatever the page's "
                "current state happens to be. Per RFC 7230 §3.2.2, this may be repeated as "
                "several `If-Match:` header lines instead of one comma-joined line -- both "
                "forms are accepted identically."
            ),
        ),
    ] = None,
) -> Response:
    storage.delete_page(
        path,
        author=author,
        if_match=_join_repeated_header(if_match),
        require_precondition=settings.require_write_preconditions,
    )
    # A bare `Response(status_code=204)`, not the implicit `None` return
    # this used to end with -- found auditing this in round 39: with no
    # `response_class=` override and a `-> None` return, FastAPI falls
    # back to building its DEFAULT `JSONResponse` for this route, even
    # though there's no body to serialize -- confirmed live, it sent an
    # empty body (correct) alongside a `Content-Type: application/json`
    # header (not correct: nothing about this response IS JSON). The
    # generated OpenAPI schema for this same `204` already correctly shows
    # no `content`/media-type at all (FastAPI knows the return annotation
    # is `None`), so the real, shipped runtime behavior diverged from this
    # route's own generated contract -- a strict OpenAPI-conformance
    # checker, or an intermediary that treats `Content-Type` as a promise
    # about a corresponding representation, would see a header the spec
    # says shouldn't be there. Returning a `Response` directly (with no
    # `media_type`, so no `Content-Type` header at all) bypasses FastAPI's
    # own default-response-building path entirely, matching the schema.
    return Response(status_code=204)
