"""A single shared piece of ASGI middleware fixing a gap in FastAPI's
default routing: GET routes silently don't support HTTP HEAD.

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

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from wiki_api.errors import unmapped_exception_response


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
    unhandled exception -- found auditing this in round 40. `wiki_api.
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

    Importing from `wiki_api.errors` is what keeps the two in step, and is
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
