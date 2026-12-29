"""This app's two pieces of ASGI middleware.

Both are about the request as a whole rather than about any one route,
which is why neither is a per-route dependency and why both live here.

`CrossSiteWriteGuard` refuses a state-changing request that the browser
itself reports came from another site -- see its own docstring for the
measurement, and for why the header it reads is `Sec-Fetch-Site` and not
`Origin`.

`HeadAsGetMiddleware` fixes a gap in FastAPI's default routing: GET routes
silently don't support HTTP HEAD. Everything below the rule is that
finding.

---

`starlette.routing.Route.__init__` -- the base class FastAPI's own
`APIRoute` extends -- explicitly does `if "GET" in self.methods:
self.methods.add("HEAD")`, so a bare Starlette app gets HEAD support on
every GET route for free. `fastapi.routing.APIRoute.__init__` does NOT
call that logic (or any equivalent) -- it builds `self.methods` directly
from whatever `methods` argument the caller passed
(`{m.upper() for m in methods}`), with no HEAD augmentation step at all --
found auditing this in round 38. Every single `@app.get(...)`/
`@router.get(...)` in this app is sugar for `methods=["GET"]`, so without
this fix, EVERY GET route -- `/health` (used by HEAD-based health checks/
load balancers, a very common pattern specifically chosen to save
bandwidth over a full GET), every `/pages/*`, `/wiki/*`, `/assets/*`,
`/recent-changes`, `/graph` route -- silently 405'd on a HEAD request
(with `Allow: GET`) instead of RFC 7231 §4.3.2's expected
GET-without-a-response-body behavior. Verified against this project's
exact resolved dependency versions (fastapi==0.141.1, starlette==1.3.1,
both matching pyproject.toml's declared floor) -- not a hypothetical/
future-version concern, and not something Starlette's own auto-HEAD
behavior compensates for once FastAPI's `APIRoute` is in the picture.

Fixed at the ASGI layer (this middleware), not by adding "HEAD" to each
route's own `methods` set: a first version of this fix DID exactly that
(a custom `APIRoute` subclass, wired in as every router's `route_class`)
and it correctly fixed the HTTP-level behavior -- but broke something
else. FastAPI's OpenAPI generator (`get_openapi_path`) iterates
`route.methods` to emit one documented operation PER METHOD, while
`route.unique_id` (the default `operationId` source) is computed ONCE per
route object from an arbitrary single method (`list(route.methods)[0]`,
`fastapi/utils.py`'s `generate_unique_id`) -- so a route whose `methods`
became `{"GET", "HEAD"}` produced TWO schema operations (one under
`"get"`, one under `"head"`) sharing the exact SAME `operationId`, which
is invalid per the OpenAPI spec ("operationId ... MUST be unique among
all operations described in the API") and logged a "Duplicate Operation
ID" `UserWarning` on every app startup, for every single route in the
whole API. There's no supported way to make FastAPI's per-route
`unique_id` vary by method (it isn't recomputed per method in that
loop) short of registering a genuinely separate second `APIRoute` object
per method -- real, but more moving parts (duplicating every route's full
dependency/response-model/schema configuration a second time) than
needed for what's fundamentally a transport-level concern.

Converting a HEAD request into an internal GET *before* it ever reaches
FastAPI's router -- and trimming the response body back out on the way
back -- means the router (and therefore the OpenAPI generator, which only
ever inspects route objects, never live traffic) never sees "HEAD" at
all. The generated schema is byte-for-byte identical to before this fix;
every route becomes HEAD-capable at the HTTP level as a side effect of
already being GET-capable, with zero additional routes or per-route
configuration.
"""

import logging

from fastapi.responses import JSONResponse
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from moziwiki.errors import unmapped_exception_response

logger = logging.getLogger(__name__)

#: RFC 7231 §4.2.1's safe methods, the ones a cross-site page has always
#: been able to make a browser send and which change nothing when it does.
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

#: The two `Sec-Fetch-Site` values that mean "this request came from this
#: wiki itself": `same-origin` is one of its own pages; `none` is a user
#: action with no page behind it at all (a typed URL, a bookmark). Every
#: other value is somebody else's page -- including `same-site`, a
#: different host under the same registrable domain, which is exactly the
#: neighbour a wiki on an internal domain would be attacked from.
_OWN_PAGES = frozenset({"same-origin", "none"})


class CrossSiteWriteGuard:
    """Refuses an unsafe-method request the browser reports came from
    another site -- CSRF, with no configuration at all.

    SPEC §3 leaves real authentication out of this POC, and the deployment
    argument under it is "trusted internal network". That argument is about
    who can send packets to the port. A cross-site write routes around it
    without contradicting it, because the attacker never touches the
    network: the client is the victim's own in-network browser, reaching
    the port on their behalf from a page on any site they happen to have
    open. The set of callers is strictly larger than the set of hosts that
    can dial the port, and no amount of network placement narrows it. So
    this is NOT the "no auth yet" decision being re-argued -- authentication
    is still out of scope, and this class does not add any.

    Most of this app's writes were already out of a page's reach, but not
    all, and the exceptions are the two least expected. A browser sends a
    cross-origin request without first asking permission (a preflight) only
    when it is "simple": method GET/HEAD/POST, and a `Content-Type` of
    `application/x-www-form-urlencoded`, `multipart/form-data` or
    `text/plain`. `PUT` and `DELETE /pages/{path}` fail that on the method.
    `POST /pages/{path}/move`, `/check-links` and `/preview` fail it on
    their JSON bodies -- and their preflight is refused by the plain absence
    of any CORS middleware in this app, so the real request is never sent.
    The other two are simple:

    * `POST /reconcile` takes NO body at all, so a bare `<form
      action="https://wiki/reconcile" method="post">` submits it -- no
      script, no `fetch()`, nothing for a Content-Type rule to catch;
    * `POST /assets` is `multipart/form-data`, which is on that safelist by
      name -- `<form enctype="multipart/form-data">` sends it, and so does
      `fetch()` with a `FormData` body.

    Measured through the real app before this class existed, with `Origin:
    https://evil.example` and `Sec-Fetch-Site: cross-site`: `POST /assets`
    returned **201** with `attachments/evil.png` written into the vault, and
    `POST /reconcile` returned **200** having committed an `(external
    edit)` version of a page. That the attacking page cannot READ either
    reply (no `Access-Control-Allow-Origin` comes back) changes nothing --
    the write has already happened, and both of these are worth doing
    blind.

    **`Sec-Fetch-Site`, not `Origin`**, for two reasons that are both about
    what this app can know.

    A `Sec-Fetch-*` header is a forbidden header name: a page cannot set
    one, change one, or delete one, through `fetch()`, `XMLHttpRequest` or
    a `<form>` alike. The value is the browser's own verdict, and in a CSRF
    the browser is the one party that has all the facts.

    And it states a RELATIONSHIP rather than an address, so this app never
    has to know its own. An `Origin` allowlist is a string comparison
    against this app's scheme/host/port, and behind a TLS-terminating proxy
    it has none of the three: the app sees `http`, an internal hostname and
    an internal port, while the browser sends the public
    `https://wiki.example.com`. Such a check could only ship as a setting
    that defaults to off, and a defence that defaults to off is one nobody
    has. This project has already paid for that lesson once, in the one
    place where it does compare origins: round 47 (`docs/AUDIT-ROUND-47.md`,
    fixed in `main.mount_mcp()`) found the MCP mount passing bare hosts as
    the SDK's `allowed_origins`, arming a check that could only reject --
    every MCP client that sent an `Origin` at all got 403, at no setting.
    That fix works because MCP already REQUIRES the operator to configure
    `WIKI_MCP_ALLOWED_HOSTS`; the anonymous browser routes have no such
    setting to hang an origin on, and inventing one would mean shipping it
    off. `Sec-Fetch-Site` has nothing to compare and nothing to configure,
    which is why this fix adds no `Settings` field, no env var and no
    `.env.example` line.

    **A missing header passes.** That is deliberate. curl, the importer
    under `scripts/import-linkbrain-wiki/`, MCP clients and every other
    non-browser caller send no fetch metadata at all, and those are exactly
    the callers the "trusted network" argument really does cover. It is not
    a hole a page can walk through, because a page cannot suppress the
    header; only a non-browser client can omit it, and a non-browser client
    was never the CSRF threat. A browser too old to send `Sec-Fetch-*`
    (pre-2020) gets no protection here -- that is the status quo for that
    browser, not a regression from it.

    Enforced at the ASGI layer, above the router, which buys three things a
    route dependency would not. A new write route is covered the day it is
    written rather than the day someone remembers the dependency --
    `POST /assets` is itself the argument for that, having arrived as an
    upload route with no checklist behind it. The `/mcp` mount is covered
    too, which a FastAPI dependency cannot reach at all (it is a mounted
    ASGI app, not a route). And the refusal lands before routing, body
    parsing and validation, so a rejected upload puts no bytes in the vault
    and a rejected sweep commits nothing -- there is no window in which the
    work is done and only the response is withheld.

    The price of refusing that early is that the request body is never
    drained: a large rejected upload may reach the client as a connection
    reset rather than as this 403. Reading a body in order to reject it
    politely would spend exactly the resource the refusal exists to
    protect, so the reset is the better end.

    The response is BUILT here rather than raised, because `errors.py`'s
    exception handlers are registered on the app this middleware WRAPS --
    an `HTTPException` raised at this layer has nobody to catch it. The
    `{"detail": ...}` shape is the one every other refusal in this app
    uses, which keeps `edit_save.js:83`'s `errBody.detail` correct for a
    response it should never realistically see.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"].upper() not in _SAFE_METHODS:
            site = Headers(scope=scope).get("sec-fetch-site")
            if site is not None and site.lower() not in _OWN_PAGES:
                logger.warning(
                    "refused %s %s: browser reported Sec-Fetch-Site: %s",
                    scope["method"],
                    scope.get("path", ""),
                    site,
                )
                response = JSONResponse(
                    status_code=403,
                    content={
                        "detail": (
                            "cross-site write refused: this wiki accepts writes only from its own "
                            "pages (Sec-Fetch-Site)."
                        )
                    },
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class HeadAsGetMiddleware:
    """Pure ASGI middleware (see this module's own docstring for why this
    layer, not the routing layer): a HEAD request is handled as a GET
    request against the wrapped app, with the response body stripped back
    out before it reaches the client. Per RFC 7231 §4.3.2, a HEAD response
    keeps the SAME headers a GET response would have had (including
    `Content-Length`, if the underlying response set one) -- only the body
    itself is omitted -- so this only ever replaces the BYTES of each
    `http.response.body` message with `b""`, never touches
    `http.response.start`/headers, and preserves a streamed response's own
    `more_body` framing exactly (each real chunk becomes an empty chunk at
    the same point in the stream, not one chunk collapsed into another).

    One accepted inefficiency, not a functional gap: `assets.py`'s
    `FileResponse` has its OWN built-in HEAD short-circuit (reads
    `scope["method"]` directly to skip opening/streaming the file
    entirely) -- which never fires here, since by the time a request
    reaches that route the scope's method has already been rewritten to
    "GET" by this middleware. The file still gets fully read and
    streamed, just with the resulting bytes discarded at this outer
    layer instead of never being read at all. Real, but bounded by this
    POC's own local wiki assets (nothing web-scale), and correctness --
    not knowing in advance NOT to still enforce Range/If-Range/etc.
    exactly like a real GET would -- matters far more here than shaving
    one disk read off an uncommon request shape.

    Also catches (and body-strips) the fallback response for a TRULY
    unhandled exception -- found auditing this in round 40. `moziwiki.
    errors.register_exception_handlers()` registers a catch-all
    `@app.exception_handler(Exception)` specifically so nothing ever falls
    through to Starlette's own bare-text 500 -- but Starlette's
    `Starlette.build_middleware_stack()` special-cases a handler
    registered for `Exception` (or the literal status code `500`):
    instead of adding it to `ExceptionMiddleware`'s own per-type dict
    (which sits BELOW this middleware, so a response it builds naturally
    flows back out through `strip_body` above), it installs that handler
    as `ServerErrorMiddleware`'s OWN dedicated `handler` parameter --
    and `ServerErrorMiddleware` sits ABOVE this middleware in the stack,
    using its own original, un-wrapped `send` closure. Confirmed directly
    against `starlette.applications.Starlette.build_middleware_stack`'s
    actual source (`if key in (500, Exception): error_handler = value`) --
    not a hypothetical reading of the docs. So `errors.py`'s catch-all
    handler DOES correctly produce this app's usual `{"detail": ...}` JSON
    shape for an otherwise-unhandled exception on a GET (or any other
    non-HEAD) request -- verified directly -- but for a HEAD request
    specifically, that response is built and sent entirely OUTSIDE this
    middleware's own `strip_body` wrapping, so it still carries a full,
    non-empty body, exactly the bug this whole class exists to prevent.

    Fixed by catching the exception here too: if `self.app(...)` raises
    with no response ever having started (tracked via `response_started`,
    the same "has `http.response.start` already gone out" signal
    `ServerErrorMiddleware`'s OWN `_send` wrapper uses for the identical
    purpose -- see its source), this builds and sends the fallback through
    `strip_body`, THEN re-raises the original exception unchanged so it
    still propagates up to `ServerErrorMiddleware` for the ASGI server's
    own logging -- matching Starlette's own "we always continue to raise"
    comment on that exact code path. `ServerErrorMiddleware` itself
    checks the identical `response_started` signal before ever attempting
    to send its own fallback, so it correctly sees a response already
    went out and sends nothing further -- no double-response, no ASGI
    protocol violation.

    That fallback is `errors.unmapped_exception_response()` -- the very
    response the app's own registered `Exception` handler returns -- and
    NOT, as this paragraph said until round 49, "the SAME fallback
    `ServerErrorMiddleware.error_response()` itself would". Two things were
    wrong with that. `error_response()` is unreachable in this app at all:
    Starlette only calls it in the `elif self.handler is None` branch
    (`starlette/middleware/errors.py`), and
    `errors.register_exception_handlers()` always installs a handler. And
    copying it broke this class's OWN stated contract one paragraph up --
    a HEAD response keeps the headers the same GET would have had. A bare
    `PlainTextResponse("Internal Server Error", 500)` sets
    `content-type: text/plain; charset=utf-8` and `content-length: 21`,
    where the same request as a GET comes back `application/json` and 34
    (measured, both logging the same unhandled exception). The body was
    correctly stripped; the headers were a different representation's, so a
    cache or proxy that used the HEAD to learn the type and size of what a
    GET would return was told the wrong type and a length 13 bytes short.
    This paragraph used to end "The path is reachable -- `errors.py`'s own
    catch-all comment cites `assets.py`'s documented `FileResponse` TOCTOU
    `RuntimeError` (an asset deleted between the stat and the send) as a
    concrete trigger." Round 52 measured that example and it is not one, for
    two independent reasons; `errors.py`'s catch-all comment now carries the
    measurement in full. In short: that `RuntimeError` is raised only in
    Starlette's `if self.stat_result is None:` branch, which `get_asset()`'s
    always-passed `stat_result=` makes dead, and the exception a deleted
    asset really produces (`FileNotFoundError`, from the `anyio.open_file`
    inside `FileResponse._handle_simple`) is raised AFTER
    `http.response.start` has gone out -- so `response_started` is already
    True and this fallback deliberately does nothing. Reproduced on HEAD
    specifically: 200, `content-length: 4008`, empty body, exception logged.
    The one thing to keep in mind for THIS class is that a HEAD reaches
    `FileResponse` with the method already rewritten to GET, so Starlette's
    own `send_header_only` short-circuit -- which would have skipped the
    open entirely -- does not apply.

    What this fallback is for is therefore an unmapped exception raised
    BEFORE any byte is on the wire: in a route function, in a dependency, or
    in response serialization. That is where every exception this app itself
    raises comes from, and it is the only place where an ASGI-level handler
    can still decide the answer.

    Importing from `moziwiki.errors` is what keeps the two in step, and is
    the one thing in this module that is about THIS app rather than about
    FastAPI: a second, independently written 500 body here would drift, and
    drifting is precisely the bug.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"].upper() != "HEAD":
            await self.app(scope, receive, send)
            return

        # A `dict` copy, not a mutation of the caller's own `scope` object --
        # ASGI servers/other middleware further up the stack may still hold
        # a reference to the original and reasonably expect it to keep
        # reflecting the REAL request method (e.g. for access logging).
        get_scope = {**scope, "method": "GET"}

        response_started = False

        async def strip_body(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            if message["type"] == "http.response.body" and message.get("body"):
                message = {**message, "body": b""}
            await send(message)

        try:
            await self.app(get_scope, receive, strip_body)
        except Exception:
            # See this class's own docstring for why this can still
            # happen even with errors.py's catch-all exception handler
            # registered: a handler for `Exception`/500 is installed
            # ABOVE this middleware, not below it, so it never went
            # through `strip_body` in the first place -- send the
            # identical response ourselves, correctly stripped, before
            # re-raising for the ASGI server's own logging.
            if not response_started:
                await unmapped_exception_response()(get_scope, receive, strip_body)
            raise
