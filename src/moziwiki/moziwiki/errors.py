"""Maps storage-layer exceptions to HTTP responses.

Centralizing this here keeps routers free of try/except boilerplate and
keeps `moziwiki.storage` importable/testable without any FastAPI dependency
(see `storage/exceptions.py`).
"""

import logging

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler as _default_http_exception_handler
from fastapi.exceptions import RequestValidationError, ResponseValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.routing import BaseRoute, Match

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
)

logger = logging.getLogger(__name__)

# (exception type, status code) for every handler that's just
# `JSONResponse(status_code=..., content={"detail": str(exc)})` -- no
# custom logic, no extra response fields. Registered in a loop below
# rather than as N nearly-identical handler functions: it's the same
# behavior, just without register_exception_handlers() itself growing one
# more near-duplicate nested function (and one more branch ruff's mccabe
# check counts) per exception type this app adds a mapped 500/4xx for.
# Handlers with real custom logic (ResponseValidationError/
# RequestValidationError's message-shape normalization, PageConflictError's
# extra expected_version/current_version fields) stay as their own
# explicit functions below, where that logic is easier to read.
_SIMPLE_DETAIL_HANDLERS: tuple[tuple[type[Exception], int], ...] = (
    (PageNotFoundError, 404),
    (VersionNotFoundError, 404),
    (InvalidPagePathError, 400),
    # 409, NOT 412: a conflict the server discovered on its own, with no
    # client expectation to have been wrong about -- see
    # `_handle_conflict` below, whose own comment draws exactly this line
    # for PageConflictError.
    (DestinationExistsError, 409),
    # 409 for the same reason, one step earlier -- found auditing this in
    # round 47. `DestinationExistsError` is "that exact path is taken";
    # this is "a DIFFERENT path in the same directory renders identically
    # to the one you asked for", which is equally something the client had
    # no way to predict and equally nothing an If-Match could have fixed.
    # Its whole message is client-supplied `rel_path` plus fixed prose --
    # no OSError text, no server filesystem path -- so it is safe under
    # this table's bare `{"detail": str(exc)}` handler.
    (CompositionTwinError, 409),
    # 409 for the third time, and the row that has to come with a warning
    # about ORDER-INDEPENDENCE: `LiveFileChangedError` is a SUBCLASS of
    # `StorageCorruptionError` two rows down, so both rows match it.
    # Starlette resolves a handler by walking the raised type's own MRO
    # (`ExceptionMiddleware._lookup_exception_handler`), never by
    # registration order, so the subclass row wins wherever it sits in
    # this tuple -- but a reader who assumes first-match-wins would move
    # it and change nothing, and a reader who assumes last-match-wins
    # would move it and think they had.
    #
    # Why 409 rather than the 500 it inherited until round 52: this is a
    # conflict the SERVER discovered on its own -- another program saved
    # the page between this request's capture and its rename -- with no
    # client expectation to have been wrong about, which is the same line
    # the two rows above draw. `LiveFileChangedError`'s own docstring
    # (storage/exceptions.py) had already written this fix down, and
    # shipping it as a 500 was measurably wrong in practice, not just on
    # paper: a browser save colliding with an Obsidian save is an ORDINARY
    # event in the deployment SPEC §4.5 describes, and a 500 is what a
    # reverse proxy logs as a server fault, what uptime monitoring counts
    # as downtime, and the one status a retry-on-5xx client is most likely
    # to retry -- against a write the server deliberately refused. The
    # refusal message itself is unchanged and still reaches the client;
    # only the status did.
    (LiveFileChangedError, 409),
    # 422: a real resource, but its current on-disk representation can't be processed.
    (PageEncodingError, 422),
    # 422, and the second row carrying the order-independence warning
    # above: `UnstorableTextError` is a subclass of
    # `StorageCorruptionError` two rows down, and the MRO walk is what
    # picks it, not this tuple's order.
    #
    # A 422 rather than that parent's 500 because this one is genuinely
    # about the request: the text the client sent cannot be committed,
    # nothing was written, and the same save with that phrase reworded
    # succeeds. See the exception's own docstring for why it is refused
    # before the commit rather than detected after it.
    (UnstorableTextError, 422),
    # 500s: never the client's fault -- str(exc) is safe to expose for all
    # three, see their own docstrings in storage/exceptions.py on why.
    (StorageMisconfiguredError, 500),
    (StorageAccessError, 500),
    (StorageCorruptionError, 500),
)

# Every `loc` kind pydantic/FastAPI can report for a RequestValidationError,
# used by _handle_validation_error below to strip the containing location
# uniformly instead of just "body" -- see that function's own comment.
_VALIDATION_LOC_KINDS = {"body", "query", "path", "header", "cookie"}

# Pydantic v2's own auto-injected prefix on a `ValueError`'s message raised
# from inside a bare `raise ValueError(...)` in a custom `@field_validator`
# (confirmed directly against the installed pydantic-core: every one of
# PageWriteRequest's content/message field_validators in schemas.py raises
# exactly this way) -- used by `_handle_validation_error` below to strip it
# before building the client-facing `detail` string. Found auditing this in
# round 43: this handler's own docstring already documents its goal as a
# clean `"<field>: <message>"` shape with the CONTAINING LOCATION stripped
# (`_VALIDATION_LOC_KINDS` above), but never accounted for pydantic-core
# ALSO prepending this literal boilerplate to the message half specifically
# -- confirmed live: a control-character rejection on `content` returned
# `"content: Value error, content must not contain control characters..."`,
# not the intended `"content: content must not contain control
# characters..."`. This is pydantic-internal wording a client has no
# principled reason to see (it says nothing about WHAT was wrong, only
# HOW the validator happened to be written -- a bare `raise ValueError`
# inside a `@field_validator`, as opposed to pydantic's own built-in
# constraint violations, e.g. a `Field(max_length=...)` breach, whose
# `msg` never carries this prefix at all), and it duplicates the field
# name already supplied by the `"<field>: "` half this handler builds
# separately.
_VALUE_ERROR_PREFIX = "Value error, "

# Every standard HTTP method this app's own routes could conceivably be
# registered under -- used by `_allowed_methods_for_request()` below to
# probe, one at a time, whether a GIVEN request's exact path accepts it.
# TRACE/CONNECT excluded: neither is (or reasonably could be) a method any
# route in this app -- or any typical FastAPI app -- is ever registered
# under, and both are handled specially (if at all) well below the ASGI
# routing layer this probes.
#
# "HEAD" is included because it really does match, on part of the surface:
# FastAPI registers `/openapi.json`, `/docs`, `/docs/oauth2-redirect` and
# `/redoc` as plain `starlette.routing.Route`s, and `Route.__init__` does
# `if "GET" in self.methods: self.methods.add("HEAD")` -- so `POST
# /openapi.json` answers 405 with `Allow: GET, HEAD` (measured), both now
# and before this round-41 fix, since Starlette's own `Route.handle()`
# builds its `Allow` from that same set. This app's OWN routes are the
# other half: FastAPI's `APIRoute` does not add HEAD, so `route.methods`
# for each of them is `{"GET"}`, and `HeadAsGetMiddleware` (routing.py)
# has already rewritten a genuine HEAD request to GET before the probe
# runs -- which is why `Allow` on those routes never mentions the HEAD
# they nevertheless serve. Found auditing this in round 47: this comment
# used to call HEAD dead weight that "never actually contributes a match
# today", generalizing from this app's own routes to a surface that also
# contains four routes it does not register.
_PROBE_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")

#: A placeholder that is deliberately NOT a real HTTP method (RFC 7231/
#: RFC 5789/etc. define none like it) -- used by
#: `_route_matches_regardless_of_method()` below purely as a probe value.
#: Any route whose `.matches()` still returns `Match.FULL` for THIS
#: clearly-bogus method is, definitionally, not discriminating by method
#: at all for this path -- see that function's own docstring for why that
#: matters.
_BOGUS_PROBE_METHOD = "X-ROUND42-NOT-A-REAL-METHOD"


def unmapped_exception_response() -> JSONResponse:
    """The 500 this app answers with when nothing else maps the exception.

    Module-level and PUBLIC, unlike every other handler in this file, because
    it has a second caller: `routing.HeadAsGetMiddleware` builds this same
    response itself for a HEAD request -- found auditing this in round 49.
    Starlette installs a handler registered for `Exception`/500 on
    `ServerErrorMiddleware`, which sits ABOVE that middleware and uses its
    own un-wrapped `send`, so `_handle_unmapped_exception`'s response never
    reaches a HEAD client at all and the middleware has to produce the
    fallback. Built here rather than spelled out a second time in
    routing.py so the two cannot drift: the whole point of the middleware's
    fallback is that a HEAD response carries the headers the same GET would
    have had (RFC 7231 4.3.2), which a second, independently written body
    would quietly stop being.

    A fresh `JSONResponse` per call, not a shared instance -- a `Response` is
    consumed by being called as an ASGI app and is not safe to reuse across
    concurrent requests.

    The exception's own message never appears in `detail`: see
    `_handle_unmapped_exception`, which logs it instead.
    """
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


def _route_matches_regardless_of_method(route: BaseRoute, probe_scope: dict) -> bool:
    """True if `route.matches()` returns `Match.FULL` for `probe_scope`
    EVEN WITH a deliberately bogus, never-real method substituted in --
    meaning this route's own path-matching logic never actually consults
    `scope["method"]` at all (`starlette.routing.Mount` is exactly this
    shape: it delegates ALL method handling to whatever ASGI app it
    wraps, invisible to the generic `BaseRoute.matches()` interface).

    Found auditing this in round 42, layered on top of that SAME round's
    `root_path`-reset fix (see `_allowed_methods_for_request()`'s own
    docstring for the full story of both fixes together): once probing
    correctly reaches a `Mount` at all, treating its own `Match.FULL` the
    same way as an ordinary `Route`'s -- "this method is allowed" -- is
    WRONG, not just imprecise: a `Mount` matches EVERY method
    indiscriminately at this layer, so naively trusting that would report
    every one of `_PROBE_METHODS` as allowed for `/static/...`, when
    `StaticFiles` (the actual wrapped app) only accepts `GET`/`HEAD` --
    an actively MISLEADING `Allow` header is worse than a merely absent
    one. Mutates `probe_scope["method"]` as a side effect (the same
    scratch scope `_allowed_methods_for_request()` reuses across every
    route/method combination) -- callers must set the METHOD they
    actually care about again afterward, same as after any other probe.
    """
    probe_scope["method"] = _BOGUS_PROBE_METHOD
    match, _ = route.matches(probe_scope)
    return match == Match.FULL


def _allowed_methods_for_request(request: Request) -> set[str]:
    """Every HTTP method that would resolve to a REAL route (a
    `Match.FULL`, not just `Match.PARTIAL`) for this exact request's path
    -- see `_handle_http_exception()`'s own docstring for the round-41
    finding this exists to fix.

    Deliberately does NOT inspect any route object's own `.methods`
    attribute directly (an earlier version of this fix tried exactly that,
    unioning `route.methods` across every route whose path matched) --
    found auditing THAT version in round 41, before it ever landed: this
    FastAPI version's own `include_router()` no longer flattens a
    sub-router's routes directly into `app.routes` the way older versions
    did. Each `include_router()` call instead adds ONE opaque
    `fastapi.routing._IncludedRouter` wrapper object (confirmed directly:
    `type(app.routes[...])` for every route this app's own `pages_router`/
    `wiki_router`/`assets_router`/`views_router` contributes), which has NO
    `.methods` attribute of its own at all -- `getattr(route, "methods",
    None)` on it silently returned `None` for every route registered via
    `include_router()`, i.e. nearly this entire app's real API surface,
    so that earlier version's fix looked correct in isolation but measured
    exactly nothing for the actual `/pages/{path}` routes it was written
    to fix (caught before landing by re-testing live against a running
    request, not just trusting the code read correctly -- see this
    project's own established practice of verifying every fix against
    real behavior, not assumption).

    `_IncludedRouter` DOES correctly implement the standard `BaseRoute.
    matches(scope) -> (Match, Scope)` interface every route type (bare
    `Route`, `Mount`, `APIRoute`, this wrapper) shares -- it delegates to
    its own wrapped sub-router's `matches()` internally, so probing THAT
    (once per candidate HTTP method, substituting it into a scratch copy
    of `scope["method"]`) is robust to whatever internal representation
    this or any future FastAPI version wraps routes in, since it relies
    only on that one stable, public-contract method every route object
    must implement -- never on a specific route CLASS's own private
    attributes.

    Probes against a COPY of `request.scope` with `root_path` explicitly
    reset -- found auditing this in round 42, a genuine (if narrow: this
    app has exactly one Mount, `/static`, main.py) gap in the round-41
    version of this fix, which probed the LIVE `request.scope` directly.
    `Mount.matches()` (routing.py) -- unlike a plain `Route`'s own
    `matches()` -- MUTATES its child scope's `root_path` on every REAL
    match (`child_scope["root_path"] = root_path + matched_path`), and
    `Router.app()`'s own dispatch applies that via `scope.update(
    child_scope)` -- an IN-PLACE mutation of the SAME dict `request.scope`
    wraps, not a copy. So by the time a 405 raised from WITHIN a
    Mount-routed sub-app (`StaticFiles.__call__`, which raises
    `HTTPException(status_code=405)` with no `headers` at all whenever
    `scope["method"] not in ("GET", "HEAD")`) reaches this handler,
    `request.scope["root_path"]` has ALREADY been rewritten to the
    mount's own prefix (confirmed directly: `"/static"`, not the
    original `""`) -- while `request.scope["path"]` stays the full,
    unmutated original path (confirmed: `"/static/cytoscape.min.js"`).
    `get_route_path()` (starlette/_utils.py, used internally by every
    route's own `.matches()`) computes the path RELATIVE to `root_path`
    (`path[len(root_path):]`) -- with the mutated `root_path`, this
    yields `"/cytoscape.min.js"`, missing the `/static` prefix the
    Mount's own `path_regex` (built for `"/static/{path:path}"`) needs to
    match against at all -- so EVERY route, including the Mount itself,
    failed to match anything, `allowed` came back completely empty, and
    this handler's own `if allowed_methods:` guard (below) correctly fell
    back to `_default_http_exception_handler` -- which, given
    `StaticFiles` never set an `Allow` header on its own 405 in the first
    place, produced NO `Allow` header at all. (Not actually a REGRESSION
    from round 41 specifically -- `/static`'s 405 had no `Allow` header
    either way, before or after that fix, since this exact scope-mutation
    problem meant the round-41 version's probe ALSO always found nothing
    here -- but a real, independently worth fixing RFC 7231 §6.5.5 gap
    all the same, now that this handler exists specifically to supply
    this header.)

    Fixed by resetting the probe copy's `root_path` to `scope.get(
    "app_root_path", scope.get("root_path", ""))` before probing --
    `app_root_path` is set ONCE, by whichever Mount is entered FIRST
    (`Mount.matches()`: `"app_root_path": scope.get("app_root_path",
    root_path)`), to whatever `root_path` already held at that point --
    the TOP-LEVEL app's own original value, confirmed directly to survive
    unmutated (`""` in this app's own case) even after `root_path` itself
    gets rewritten. For a request that never passed through ANY Mount
    (`/pages/{path}` and every other in-process FastAPI route), `Route.
    matches()`'s own child scope never sets `root_path`/`app_root_path`
    at all -- confirmed directly reading its source -- so `app_root_path`
    stays absent and this falls back to the CURRENT `root_path`
    unchanged, identical to round 41's own (already-correct, already-
    tested) behavior for that case.

    A SECOND, independent fix layered on top of the `root_path` one --
    caught before EITHER version of this fix ever landed, by re-testing
    live rather than trusting the `root_path` fix alone was sufficient:
    once probing correctly reaches the `Mount` route at all, `Mount.
    matches()` (confirmed reading its source) never even LOOKS at
    `scope["method"]` for path-based matching -- a `Mount` delegates
    ALL method handling to whatever ASGI app it wraps (here,
    `StaticFiles`, whose OWN internal check --
    `if scope["method"] not in ("GET", "HEAD"): raise ...` -- is
    completely invisible to the generic `BaseRoute.matches()` interface
    this function relies on). So the `root_path` fix ALONE, probed
    method-by-method the same way as every other route, made `Mount`
    return `Match.FULL` for EVERY probed method indiscriminately --
    reporting `Allow: DELETE, GET, HEAD, OPTIONS, PATCH, POST, PUT` for
    `/static/...`, when only `GET`/`HEAD` genuinely work. That's WORSE
    than the missing-header gap it fixed: an absent `Allow` header is an
    RFC 7231 §6.5.5 violation, but a WRONG one actively misleads a client
    into believing methods that will 405 are safe to use.
    `_route_matches_regardless_of_method()` below detects this shape (by
    probing a deliberately bogus, never-real method string and checking
    for `Match.FULL` -- the same "ask the object itself, don't assume
    based on type" philosophy the `root_path`/`_IncludedRouter` fixes
    above already use) and excludes any such route from contributing to
    `allowed` at all, rather than trusting information it cannot actually
    provide -- restoring the honest "no `Allow` header" outcome for
    `/static` specifically (same as before either fix, an accepted,
    still-RFC-noncompliant-but-at-least-not-MISLEADING gap this app has
    no generic way to close: discovering `StaticFiles`'s own true
    accepted-method set would require hardcoding knowledge of that one
    specific ASGI app's internals, not a general `BaseRoute`-interface
    fact), while leaving every genuinely method-discriminating route
    (`/pages/{path}` and everything else in this app) completely
    unaffected -- confirmed directly that `Route`/`_IncludedRouter`
    objects correctly return `Match.PARTIAL`, never `Match.FULL`, for a
    bogus method, so they're never wrongly excluded by this check.
    """
    allowed: set[str] = set()
    probe_scope = dict(request.scope)
    probe_scope["root_path"] = request.scope.get("app_root_path", request.scope.get("root_path", ""))
    for route in request.app.routes:
        if _route_matches_regardless_of_method(route, probe_scope):
            continue
        for method in _PROBE_METHODS:
            probe_scope["method"] = method
            match, _ = route.matches(probe_scope)
            if match == Match.FULL:
                allowed.add(method)
    return allowed


async def _handle_http_exception(request: Request, exc: StarletteHTTPException) -> Response:
    """Overrides FastAPI's own default `HTTPException` handler -- registered
    under the SAME key (`starlette.exceptions.HTTPException`, the base class
    `fastapi.HTTPException` itself subclasses, and the exact key FastAPI's
    own `FastAPI.__init__` uses for its default `setdefault(HTTPException,
    http_exception_handler)` registration) -- so this replaces it for every
    status code, not just 405. Every OTHER status code (`get_author()`'s
    422s, and any other plain `HTTPException` this app or FastAPI itself
    raises) is delegated straight through to FastAPI's own unmodified
    `http_exception_handler` below, byte-identical to this app's pre-
    existing behavior.

    A MODULE-LEVEL function, not nested inside `register_exception_handlers()`
    like every other handler in this file -- found auditing this in round
    41: this handler's own branch count, once written out in full (see
    below), pushed `register_exception_handlers()`'s own mccabe complexity
    over this project's lint budget the same way every OTHER nested handler
    in this file already contributes its own branches to that SAME count
    (ruff's C901 walks branches inside nested function bodies too, not just
    the enclosing function's own top-level statements). Registered via
    `app.add_exception_handler(...)` below instead of an `@app.
    exception_handler(...)`-decorated nested `def`, the same effect with no
    extra branches charged to `register_exception_handlers()` itself.

    Found auditing this in round 41: a 405 Method Not Allowed response MUST
    list every method the resource genuinely accepts in its `Allow` header
    (RFC 7231 §6.5.5: "the origin server MUST generate an Allow header
    field"; the header's own definition, §7.4.1, is a list of ALL methods
    supported by the target resource, not just one). But Starlette's own
    `Router.app()` (routing.py) only ever remembers the FIRST route that
    PARTIALLY matches a request (same path, wrong method) while walking
    `self.routes` in registration order -- `elif match == Match.PARTIAL and
    partial is None: partial = route` -- and that one route's
    `Route.handle()` builds the `Allow` header from ONLY its own
    `self.methods`, with zero awareness that other routes registered for
    the identical path (this app registers `GET`, `PUT`, and `DELETE` on
    `/pages/{path:path}` as three SEPARATE `@router.get`/`@router.put`/
    `@router.delete` decorators, each its own `Route` object, not one route
    with a combined method set) exist at all. Confirmed directly:
    `POST /pages/foo.md` returned `Allow: GET` only -- the `GET` route
    happens to be registered first in routers/pages.py -- silently omitting
    `PUT`/`DELETE`, even though both are genuinely valid methods for that
    exact resource. A spec-compliant client (or an `OPTIONS`-less API
    explorer/proxy that leans on a 405's `Allow` header to learn what IS
    supported, the header's whole documented purpose) would wrongly
    conclude this resource only supports reads.

    Fixed by ignoring the single `Route` Starlette's own dispatch happened
    to pick and instead re-deriving the full method set directly via
    `_allowed_methods_for_request()` (see that function's own docstring for
    exactly how, and for a SECOND, real bug this fix's own first draft had
    that a live-behavior re-check caught before it ever landed).
    """
    if exc.status_code == 405:
        allowed_methods = _allowed_methods_for_request(request)
        if allowed_methods:
            headers = dict(exc.headers or {})
            headers["Allow"] = ", ".join(sorted(allowed_methods))
            return JSONResponse(status_code=405, content={"detail": exc.detail}, headers=headers)
    return await _default_http_exception_handler(request, exc)


def register_exception_handlers(app: FastAPI) -> None:
    for exc_type, status_code in _SIMPLE_DETAIL_HANDLERS:

        def _handle_simple(request: Request, exc: Exception, status_code: int = status_code) -> JSONResponse:
            # `status_code: int = status_code` is a default-argument
            # capture, not an unused parameter -- without it every closure
            # created in this loop would share the SAME late-bound
            # `status_code` variable (the loop's final value) instead of
            # the one it was registered with, a classic Python closure-in-
            # a-loop bug.
            return JSONResponse(status_code=status_code, content={"detail": str(exc)})

        app.add_exception_handler(exc_type, _handle_simple)

    @app.exception_handler(ResponseValidationError)
    async def _handle_response_validation_error(request: Request, exc: ResponseValidationError) -> JSONResponse:
        # ResponseValidationError is a *sibling* of RequestValidationError
        # (both extend fastapi.exceptions.ValidationException directly --
        # this one is NOT a subclass of the other), so the
        # RequestValidationError handler below does not also catch it.
        # FastAPI itself registers no default handler for it either (only
        # HTTPException/RequestValidationError/WebSocketRequestValidationError
        # get a setdefault entry in FastAPI.__init__), so without this it
        # falls through to Starlette's generic ServerErrorMiddleware -- a
        # bare text/plain "Internal Server Error", breaking the
        # {"detail": ...} shape every other error in this app guarantees
        # (found auditing this in round 9: not triggered by any route
        # today, but a real coverage gap -- a route promising a response
        # shape it doesn't actually deliver is a genuine server bug, not
        # bad client input, so 500 + a server-side log entry, unlike a
        # request-validation failure which is the client's mistake).
        logger.error("Response failed validation for %s %s: %s", request.method, request.url.path, exc)
        return JSONResponse(status_code=500, content={"detail": "Internal server error: response failed validation"})

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Normalizes to the same {"detail": <string>} shape every other
        # error in this app already uses (PageNotFoundError/
        # InvalidPagePathError/PageEncodingError/PageConflictError below).
        # FastAPI's own default handler for this exception instead returns
        # {"detail": [{"type":..., "loc":..., "msg":..., "input":...}, ...]}
        # -- a shape unique to this one failure mode that nothing else in
        # this API produces (found auditing this: this app's own edit-page
        # JS, see routers/views.py's saveWikiPage(), already assumes
        # `detail` is a plain string it can concatenate straight into an
        # alert() -- `errBody.detail || resp.status`). Only the first
        # error is surfaced (not the full list FastAPI collected) to keep
        # the shape a single string, same trade-off every other handler
        # here already makes.
        first = exc.errors()[0] if exc.errors() else {}
        # `type == "json_invalid"` -- the request body isn't parseable as
        # JSON AT ALL -- gets its own branch, checked first: found
        # auditing this in round 40. Every other error type's `loc` is a
        # tuple of STRING (or, for a list item, int-index) path
        # components that build a real, meaningful field name -- but for
        # THIS one specific error type, pydantic's own `loc` is
        # `("body", <byte offset into the raw body where the parser gave
        # up>)`, not a field path at all. That integer isn't one of the
        # five known location kinds `_VALIDATION_LOC_KINDS` filters below,
        # so it survived untouched and became the "field" half of the
        # message verbatim -- a nonsensical `"1: JSON decode error"` or
        # `"5: JSON decode error"` that reads as if `1`/`5` were a real
        # field/header name, exactly the confusing, non-field-shaped
        # output this handler otherwise exists to eliminate. Deliberately
        # NOT a general "drop any non-string loc part" rule instead --
        # a list-item index (e.g. `loc = ("body", "items", 3, "name")`
        # for a list's 4th element) is genuinely useful positional
        # information for every OTHER error type, so broadening the fix
        # that far would throw away real information to fix a problem
        # that's actually specific to this one error type.
        if first.get("type") == "json_invalid":
            # `ctx["error"]` carries the ACTUAL underlying parser message
            # (e.g. "Expecting property name enclosed in double quotes")
            # -- more useful to a client than the generic "JSON decode
            # error" `msg` alone, and unambiguous about what's wrong
            # (the body's own syntax, not a field within it).
            parser_detail = first.get("ctx", {}).get("error") or first.get("msg", "invalid request")
            detail = f"request body is not valid JSON: {parser_detail}"
            return JSONResponse(status_code=422, content={"detail": detail})
        # `loc`'s first element is which part of the request the failing
        # field came from -- "body" for a JSON field, but just as often
        # "query"/"path"/"header"/"cookie" for a parameter (e.g.
        # GET /pages/{path}/history?limit=0, see test_pages.py's
        # test_history_limit_zero_or_negative_is_422). Filtering out only
        # "body" (found auditing this in round 37) meant a body field's
        # detail read as the clean "content: ..." this codebase intends,
        # while a query field's read as the redundant "query.limit: ..." --
        # the same kind of information (the containing location) shown for
        # one location and silently kept for the others, for no principled
        # reason. Dropping the leading location kind gives every field the
        # same clean "<field>: <message>" shape regardless of where it
        # came from.
        #
        # Only the FIRST element, never a membership filter over the whole
        # tuple -- found auditing this in round 47. `loc`'s location kind
        # is a position, not a reserved word: a field whose own NAME is one
        # of the five was erased along with it, and the message fell back
        # to the `or "request"` default. That is live today for
        # `CheckLinksRequest.path` (schemas.py), where `loc = ("body",
        # "path")` collapsed to nothing and `POST /check-links` answered
        # "request: Input should be a valid string" -- naming no field at
        # all, which is precisely what this code exists to avoid, and what
        # routers/views.py's `saveWikiPage()` pastes into an alert().
        loc = first.get("loc", ())
        if loc and loc[0] in _VALIDATION_LOC_KINDS:
            loc = loc[1:]
        field = ".".join(str(part) for part in loc) or "request"
        # `.removeprefix(_VALUE_ERROR_PREFIX)`, not `first.get("msg", ...)`
        # used directly -- see that constant's own docstring (round 43)
        # for the full reasoning: pydantic-core auto-injects this literal
        # "Value error, " boilerplate onto a bare `raise ValueError(...)`
        # from inside a custom `@field_validator` (every one of
        # PageWriteRequest's content/message checks in schemas.py), which
        # this handler's own "<field>: <message>" shape never accounted
        # for stripping -- a no-op for every OTHER message shape (pydantic's
        # own built-in constraint messages never carry this prefix, so
        # `.removeprefix()` leaves them completely unchanged).
        msg = first.get("msg", "invalid request").removeprefix(_VALUE_ERROR_PREFIX)
        detail = f"{field}: {msg}"
        return JSONResponse(status_code=422, content={"detail": detail})

    # Every exception whose handler is just `{"detail": str(exc)}` is
    # registered by the _SIMPLE_DETAIL_HANDLERS loop above rather than
    # here. This comment used to WRITE THAT TUPLE OUT -- seven types with
    # their statuses, closing "are all registered via the
    # _SIMPLE_DETAIL_HANDLERS loop above" -- and by round 52 the tuple had
    # nine rows: it had silently dropped both 409s, `DestinationExistsError`
    # and `CompositionTwinError`, i.e. exactly the two whose status is
    # neither 404/400/422 nor 500. That is the rot AGENTS.md names three
    # times over (`templating.py`'s trust-boundary count, `markup.py`'s
    # constant list,
    # `_GLOBAL_RULES_THAT_REACH_THE_PAPER`): a written-out list beside a
    # property, which falls behind the first time the property grows. It
    # also did real damage rather than merely being untidy -- a reader
    # consulting it to decide whether a new exception needed a handler
    # would conclude this loop only ever produces 404/400/422/500 and let
    # a conflict-shaped condition inherit a 500, which is precisely what
    # `LiveFileChangedError` did until round 52 gave it the 409 row above.
    # So the list is gone and not re-spelled: the tuple is a dozen lines
    # up, it is short, and it is the copy that cannot rot. Each row's own
    # comment there carries the reasoning for its status.

    # Starlette types every handler as taking a plain `Exception`.
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)  # type: ignore[arg-type]

    @app.exception_handler(Exception)
    async def _handle_unmapped_exception(request: Request, exc: Exception) -> JSONResponse:
        # A genuine catch-all -- found auditing this in round 40. Every
        # OTHER exception type this app can raise gets its own mapped
        # handler above, all producing the same {"detail": ...} JSON
        # shape -- but anything NOT registered here (a bug in this app's
        # own code, or a third-party dependency raising something this
        # app never anticipated) fell all the way through to Starlette's
        # generic ServerErrorMiddleware instead, whose fallback is a bare
        # `text/plain` "Internal Server Error" -- breaking the one
        # guarantee every other response in this app makes, the same class
        # of gap the `ResponseValidationError` handler above was already
        # added to close for a different, narrower trigger.
        #
        # This paragraph used to name a concrete trigger -- "assets.py's
        # own documented FileResponse TOCTOU RuntimeError, a concurrently-
        # deleted asset file making Starlette's FileResponse.__call__()
        # raise" -- and round 52 measured that both halves of it are
        # wrong, in opposite directions.
        #
        # That RuntimeError cannot occur here at all. Starlette raises it
        # only inside `if self.stat_result is None:` (starlette 1.3.1,
        # responses.py), and `get_asset()` always passes
        # `stat_result=stat_result` -- deliberately, per its own comment,
        # which is the whole point of passing it. There is no FileResponse
        # in this app that can take that branch.
        #
        # What a concurrently-deleted asset really raises is a
        # `FileNotFoundError` from `anyio.open_file` inside
        # `FileResponse._handle_simple` -- AFTER that method has already
        # sent `http.response.start`. This handler does run and does log
        # it, but `ServerErrorMiddleware` sends a handler's response only
        # `if not response_started`, so nothing of this response reaches
        # the wire. Reproduced deterministically (unlink the file inside a
        # wrapped `anyio.open_file`, then GET the asset through the real
        # app): the client gets `200 OK` carrying
        # `content-length: 4008`, a matching ETag and Last-Modified, and
        # ZERO body bytes -- neither the `{"detail": ...}` shape this
        # paragraph promised for that trigger, nor the bare `text/plain`
        # it named as the pre-fix behaviour. A HEAD is the same: this
        # app's own `HeadAsGetMiddleware` rewrites the method to GET, so
        # Starlette's `send_header_only` short-circuit does not apply and
        # the file is opened after the headers went out there too.
        #
        # So this handler's real value is the exceptions raised BEFORE a
        # response starts -- which is every unmapped exception raised in a
        # route function, a dependency, or response serialization, i.e.
        # everything this app itself raises. Once bytes are on the wire no
        # ASGI-level handler anywhere can change the answer, and the asset
        # TOCTOU is on the wrong side of that line. Closing it would mean
        # not sending `http.response.start` until the file is open, which
        # is Starlette's `FileResponse` to change, not this module's.
        #
        # What this does NOT do is fix the accompanying HEAD-request
        # contract violation -- found auditing this in round 47, where
        # this comment claimed it did. `Starlette.build_middleware_stack()`
        # special-cases a handler registered for `Exception`/500: instead
        # of going into `ExceptionMiddleware`'s per-type dict (which sits
        # BELOW `HeadAsGetMiddleware`, so its responses flow back out
        # through that middleware's body-stripping `send` wrapper), the
        # handler is installed as `ServerErrorMiddleware`'s own `handler`
        # -- and that middleware sits ABOVE `HeadAsGetMiddleware`, using
        # its own original, un-wrapped `send`. So THIS response is the one
        # response in the app that never passes through `strip_body`, and
        # a `HEAD` request hitting an unhandled exception would still
        # carry a real, non-empty body at the ASGI level (masked in
        # practice by uvicorn's own independent HEAD-body suppression at
        # the transport layer, but a genuine app-level violation
        # regardless). What closes it is `HeadAsGetMiddleware`'s own
        # `except Exception` fallback in moziwiki/routing.py, added in the
        # same round 40 for exactly this reason -- see that class's
        # docstring, which has described the stack correctly all along.
        # What registering a handler here DOES buy is the response BODY:
        # this app's usual `{"detail": ...}` JSON instead of
        # `ServerErrorMiddleware`'s bare `text/plain` fallback -- on every
        # method INCLUDING HEAD, and that qualifier is what round 49 had to
        # add. The sentence was unqualified and, for a HEAD request, false:
        # the fallback `HeadAsGetMiddleware` built for itself was a
        # `PlainTextResponse`, so a HEAD carried `text/plain; charset=utf-8`
        # and `content-length: 21` where the same GET carried
        # `application/json` and 34 -- i.e. exactly the bare text/plain
        # fallback this paragraph says registering a handler replaces. That
        # middleware now sends THIS response instead, which is why
        # `unmapped_exception_response()` at the top of this module is
        # public and module-level rather than inlined here.
        #
        # The exception's own message is logged (for an operator to
        # actually diagnose), never put in the client-facing `detail` --
        # unlike every OTHER handler in this file, this one's exception
        # type was never anticipated, so its message could contain
        # anything (an internal file path, a stack-trace-shaped string,
        # etc.) that this app's own established discipline elsewhere
        # (e.g. write_page()'s OSError handling) already treats as
        # unsafe to hand back to a client.
        logger.error("Unhandled %s for %s %s: %s", type(exc).__name__, request.method, request.url.path, exc)
        return unmapped_exception_response()

    @app.exception_handler(PreconditionRequiredError)
    async def _handle_precondition_required(request: Request, exc: PreconditionRequiredError) -> JSONResponse:
        # 428 Precondition Required (RFC 6585 §3), not 412 and not 409. The
        # distinction from its 412 sibling below is exactly the one RFC 6585
        # draws: 412 is "you stated an expectation and it was false"; this is
        # "you stated none, and this write would have destroyed something".
        # RFC 6585 §3's own rationale text describes only this scenario --
        # the lost-update problem -- and explicitly recommends the server
        # reply with 428 so the client can "GET the resource's state,
        # modify it, and PUT it back" conditionally.
        #
        # `Retry-After` is deliberately absent: this is not transient. The
        # request will fail identically forever until the client adds a
        # precondition, and hinting otherwise would invite exactly the
        # blind retry loop this exists to prevent.
        return JSONResponse(status_code=428, content={"detail": str(exc)})

    @app.exception_handler(PageConflictError)
    async def _handle_conflict(request: Request, exc: PageConflictError) -> JSONResponse:
        # 412 Precondition Failed, not 409 Conflict: this is always raised
        # from a failed If-Match/If-None-Match precondition (see
        # storage/local.py's write_page), and RFC 7232 §4.2 is explicit
        # that a false precondition on a non-GET/HEAD request "MUST" get
        # 412 -- 409 is for a conflict the server discovers on its own
        # (e.g. two writes racing), which isn't this app's situation: the
        # *client* stated an expectation (via the header) that turned out
        # to be false. Found auditing this: this response used the wrong
        # status code since the precondition feature was first added.
        return JSONResponse(
            status_code=412,
            content={
                "detail": str(exc),
                "expected_version": exc.expected_version,
                "current_version": exc.current_version,
            },
        )
