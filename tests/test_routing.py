"""Tests for `moziwiki.routing`'s two middlewares, which need opposite
techniques.

`HeadAsGetMiddleware` is exercised at the raw ASGI-message level, and is
deliberately NOT testable through TestClient/httpx (see the first test for
why): the client-side HEAD handling both `TestClient` and a real browser use
masks exactly the gap that half of the module exists to catch.

`CrossSiteWriteGuard` is exercised the opposite way -- through conftest's
`client` fixture, against the REAL `moziwiki.main.app`, headers and all.
Building a throwaway app here and wrapping it in the middleware by hand
would test the class and not the app: measured, that style stays green with
`main.py`'s `add_middleware(CrossSiteWriteGuard)` line deleted, because the
test supplies its own wiring. Going through the fixture means these tests
fail the moment the app stops being wired up."""

import asyncio
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from moziwiki.errors import register_exception_handlers
from moziwiki.main import app as wiki_app
from moziwiki.routing import _SAFE_METHODS, HeadAsGetMiddleware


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
    status code `500`, exactly what `moziwiki.errors.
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


# What a browser puts on a request made by a page on somebody else's site.
# A page cannot set, change or remove this header -- `Sec-Fetch-*` is a
# forbidden header name -- so a test that sends it is standing in for the
# browser, not for the attacker.
CROSS_SITE = {"Sec-Fetch-Site": "cross-site"}
# What the same browser puts on a request from one of this wiki's own pages.
OWN_PAGE = {"Sec-Fetch-Site": "same-origin"}

# An author to write history entries under, so a test can tell one apart
# from a sweep's `(external edit)`.
AUTHOR = {"X-Wiki-Author": "mingi"}

_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _declared_writes() -> list[tuple[str, str]]:
    """Every state-changing operation the app DECLARES, read off its own
    OpenAPI schema rather than listed here by hand.

    The point of reading the schema is that a write route added tomorrow is
    in this list tomorrow, with nobody having to remember this file. That is
    the same property the middleware itself has and the reason it is
    app-wide middleware rather than a per-route dependency -- `POST /assets`
    arrived exactly that way, and a hand-written list here would have
    silently kept passing without it.
    """
    return [
        (method.upper(), path.replace("{path}", "Some Page.md"))
        for path, operations in wiki_app.openapi()["paths"].items()
        for method in operations
        if method.upper() not in _SAFE_METHODS
    ]


def _seed_page(client: TestClient, path: str = "Some Page.md") -> None:
    created = client.put(
        f"/pages/{path}",
        json={"content": "hello\n"},
        headers={"If-None-Match": "*", **AUTHOR},
    )
    assert created.status_code == 201, created.text


def test_no_declared_write_is_reachable_from_another_site(client: TestClient) -> None:
    """The property: NOTHING that changes state answers a page on another
    site.

    Measured before `CrossSiteWriteGuard` existed, through this same fixture:
    `POST /assets` answered 201 with the file in the vault and
    `POST /reconcile` answered 200 having committed an `(external edit)`
    version -- both without a preflight, because a multipart body and an
    empty body are both CORS-"simple". The other five writes were already
    unreachable (method, or a JSON content type), but that is a fact about
    each route's shape, which is exactly the kind of fact that changes when
    someone adds a route. Enumerating from `app.openapi()` is what makes
    this a statement about the app rather than about the two routes that
    happened to be reachable on the day it was written.

    No request bodies: the guard runs above routing and validation, so a
    request that would have been a 422 is a 403 here, and that IS the
    property -- the refusal lands before anything reads the body.
    """
    writes = _declared_writes()
    assert writes, "the schema declared no state-changing operations at all -- enumeration is broken"

    for method, path in writes:
        refused = client.request(method, path, headers=CROSS_SITE)
        assert refused.status_code == 403, f"{method} {path} was reachable from another site"
        assert "Sec-Fetch-Site" in refused.json()["detail"], f"{method} {path} refused for some other reason"


def test_the_same_writes_are_not_refused_from_the_wikis_own_pages(client: TestClient) -> None:
    """The counterweight to the test above, and the one that would catch a
    guard that simply refused every write: the identical requests, differing
    only in the browser's own verdict about where they came from, must not be
    refused.

    `!= 403` rather than a status per route -- most of these are 422 for the
    missing body they were sent without, and pinning those numbers would be
    testing the routers, not this middleware.
    """
    for method, path in _declared_writes():
        allowed = client.request(method, path, headers=OWN_PAGE)
        assert allowed.status_code != 403, f"{method} {path} was refused to the wiki's own editor"


def test_a_scripted_client_that_sends_no_fetch_metadata_still_writes(client: TestClient) -> None:
    """Absent `Sec-Fetch-*` passes, deliberately: curl, the importer under
    `scripts/import-linkbrain-wiki/` and MCP clients send none of it, and they
    are the callers SPEC §3's "trusted internal network" argument really does
    cover.

    This is fail-open, and it is safe in the one way that matters: a page
    cannot suppress the header (it is a forbidden header name), so nothing
    reachable by a browser can arrive here looking like curl.
    """
    _seed_page(client)

    swept = client.post("/reconcile")
    assert swept.status_code == 200, swept.text


def test_reads_are_never_refused(client: TestClient) -> None:
    """A safe method is a safe method wherever it came from. Reading this
    wiki from a link on another site is normal, and a guard that broke it
    would be breaking the web rather than fixing the wiki -- the whole POC
    is anonymously readable by design.
    """
    _seed_page(client)

    for path in ("/health", "/pages", "/pages/Some Page.md", "/recent-changes", "/wiki/Some Page.md"):
        for method in ("GET", "HEAD"):
            served = client.request(method, path, headers=CROSS_SITE)
            assert served.status_code != 403, f"{method} {path} was refused to a reader"


def test_a_refused_upload_never_reaches_the_vault(client: TestClient, tmp_path: Path) -> None:
    """403 is not the property; the empty vault is.

    A guard that ran after the route would return the same 403 with
    `attachments/evil.png` already written -- and an attachment has no
    history to revert (SPEC §4.10 D10), so that write would be permanent.
    Refusing above the router is what makes the refusal cost nothing.
    """
    refused = client.post(
        "/assets",
        files={"file": ("evil.png", _PNG, "image/png")},
        headers=CROSS_SITE,
    )
    assert refused.status_code == 403

    assert not (tmp_path / "wiki" / "attachments").exists(), "the refused upload still created attachments/"
    assert client.get("/assets/attachments/evil.png").status_code == 404


def test_a_refused_sweep_never_commits(client: TestClient, tmp_path: Path) -> None:
    """The same property for `POST /reconcile`, whose damage is a commit
    rather than a file.

    The out-of-band edit is real -- written straight into the vault, the way
    Obsidian or a sync client would -- so a sweep that ran WOULD have
    something to capture, and would leave an `(external edit)` version behind
    it. The history staying one entry long is the evidence that nothing ran.
    """
    _seed_page(client)
    (tmp_path / "wiki" / "Some Page.md").write_text("edited outside the app\n", encoding="utf-8")

    refused = client.post("/reconcile", headers=CROSS_SITE)
    assert refused.status_code == 403

    history = client.get("/pages/Some Page.md/history").json()
    assert [entry["author"] for entry in history] == ["mingi"]
