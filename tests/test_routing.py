"""Tests for wiki_api.routing's HeadAsGetMiddleware, at the raw ASGI-message
level -- this is deliberately NOT testable through TestClient/httpx (see the
test below for why): the client-side HEAD handling both `TestClient` and a
real browser use masks exactly the gap this file exists to catch."""

import asyncio

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from wiki_api.errors import register_exception_handlers
from wiki_api.routing import HeadAsGetMiddleware


def _run_head_request(app: FastAPI, path: str) -> tuple[list[dict], Exception | None]:
    """Drives `app` directly with a hand-built ASGI HEAD scope, bypassing
    uvicorn/httpx entirely -- both independently suppress a HEAD
    response's body at the TRANSPORT layer (verified directly against
    uvicorn's own h11_impl.py/httptools_impl.py), which would silently
    mask a body-stripping bug at this app's own ASGI-message level. This
    is the same reproduction technique the round-40 audit finding itself
    used."""
    messages: list[dict] = []
    propagated: list[Exception] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    async def main() -> None:
        scope = {
            "type": "http",
            "method": "HEAD",
            "path": path,
            "headers": [],
            "query_string": b"",
            "scheme": "http",
            "server": ("test", 80),
            "client": ("test", 123),
            "http_version": "1.1",
            "root_path": "",
            "app": app,
        }
        try:
            await app(scope, receive, send)
        except Exception as exc:  # noqa: BLE001 -- deliberately broad, re-raise is the thing under test
            propagated.append(exc)

    asyncio.run(main())
    return messages, (propagated[0] if propagated else None)


def test_unhandled_exception_on_head_request_still_gets_an_empty_body() -> None:
    """Regression test for a confirmed LOW round-40 audit finding:
    HeadAsGetMiddleware wraps `send` with its own body-stripping
    `strip_body` and passes that wrapped `send` only to
    `self.app(get_scope, receive, strip_body)` -- but
    `starlette.applications.Starlette.build_middleware_stack()`
    special-cases any exception handler registered for `Exception` (or
    status code `500`, exactly what `wiki_api.errors.
    register_exception_handlers()`'s own catch-all handler is): instead
    of adding it to `ExceptionMiddleware`'s per-type dict (which sits
    BELOW this middleware), it installs it as `ServerErrorMiddleware`'s
    OWN dedicated `handler`, which sits ABOVE this middleware and uses
    its own original, un-wrapped `send`. So a genuinely unhandled
    exception on a HEAD request used to get a real, non-empty body back
    at the ASGI-message level -- this app's own documented
    assets.py FileResponse TOCTOU RuntimeError is one concrete, real
    trigger for exactly this path."""
    app = FastAPI()
    register_exception_handlers(app)
    app.add_middleware(HeadAsGetMiddleware)

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    messages, propagated = _run_head_request(app, "/boom")

    # The exception must still propagate -- for the ASGI server's own
    # logging, matching Starlette's own "we always continue to raise"
    # behavior for this exact code path (ServerErrorMiddleware.__call__).
    assert isinstance(propagated, RuntimeError)
    assert str(propagated) == "kaboom"

    body_messages = [m for m in messages if m["type"] == "http.response.body"]
    assert body_messages, "no body message sent at all"
    assert all(m.get("body", b"") == b"" for m in body_messages)

    start = next(m for m in messages if m["type"] == "http.response.start")
    assert start["status"] == 500


def test_unhandled_exception_on_get_request_still_gets_the_full_body() -> None:
    """Regression guard: the fix above must not affect the non-HEAD case
    -- a GET request hitting the identical unhandled exception must still
    get errors.py's own clean {"detail": ...} JSON body in full, not an
    empty one."""
    app = FastAPI()
    register_exception_handlers(app)
    app.add_middleware(HeadAsGetMiddleware)

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/boom")

    assert resp.status_code == 500
    assert resp.json() == {"detail": "Internal server error"}


def test_no_double_response_when_a_downstream_handler_already_responded_on_head() -> None:
    """Regression guard: HeadAsGetMiddleware's own except-block fallback
    must only fire when NOTHING downstream already sent a response --
    an exception type this app DOES map (e.g. via ExceptionMiddleware,
    which sits below this middleware and whose responses already flow
    through strip_body normally) must not trigger a second, duplicate
    response send."""

    app = FastAPI()
    register_exception_handlers(app)
    app.add_middleware(HeadAsGetMiddleware)

    @app.get("/mapped")
    def mapped():
        raise HTTPException(status_code=404, detail="not found")

    messages, propagated = _run_head_request(app, "/mapped")

    assert propagated is None  # HTTPException IS handled -- nothing should propagate
    start_messages = [m for m in messages if m["type"] == "http.response.start"]
    assert len(start_messages) == 1, "response.start sent more than once"
    assert start_messages[0]["status"] == 404
    body_messages = [m for m in messages if m["type"] == "http.response.body"]
    assert all(m.get("body", b"") == b"" for m in body_messages)
