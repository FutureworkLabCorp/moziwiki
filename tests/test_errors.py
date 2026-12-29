"""Tests for moziwiki.errors's exception-handler registration itself, as
opposed to tests/test_pages.py etc. which exercise it indirectly through
real routes. Some registered exceptions (ResponseValidationError) aren't
reachable through any route this app actually ships today, so testing them
needs a throwaway app/route built directly against register_exception_handlers."""

import unicodedata
from typing import Annotated

from fastapi import FastAPI, Header
from fastapi.testclient import TestClient
from pydantic import BaseModel, field_validator

from moziwiki.errors import register_exception_handlers
from moziwiki.storage.exceptions import CompositionTwinError


def test_response_validation_error_is_normalized_to_detail_string() -> None:
    """Regression test for a confirmed round-9 audit finding:
    ResponseValidationError -- raised whenever a route's actual return
    value fails validation against its declared response_model/return
    type -- is a *sibling* of RequestValidationError (both extend
    fastapi.exceptions.ValidationException directly; ResponseValidationError
    is not a subclass of RequestValidationError), so it wasn't caught by
    the RequestValidationError handler, and FastAPI registers no default
    handler for it either. Left unhandled, it fell through to Starlette's
    generic ServerErrorMiddleware: a bare text/plain "Internal Server
    Error", breaking the {"detail": ...} shape every other error in this
    app guarantees."""

    class Out(BaseModel):
        x: int

    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/broken", response_model=Out)
    def broken():
        return {"x": "not-an-int"}  # violates the declared response_model

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/broken")

    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("application/json")
    assert isinstance(resp.json()["detail"], str)


def test_unmapped_exception_is_normalized_to_detail_string_not_bare_text() -> None:
    """Regression test for a confirmed LOW round-40 audit finding: any
    exception type this app doesn't explicitly map (a bug in this app's
    own code, or a third-party dependency raising something unanticipated
    -- e.g. assets.py's own documented FileResponse TOCTOU RuntimeError)
    fell all the way through to Starlette's generic ServerErrorMiddleware
    fallback -- a bare text/plain "Internal Server Error", breaking the
    {"detail": ...} shape every other error in this app guarantees, the
    same class of gap the round-9 ResponseValidationError handler above
    was added to close for a narrower trigger."""

    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    def boom():
        raise RuntimeError("kaboom")

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/boom")

    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json() == {"detail": "Internal server error"}
    # The real exception message must never leak to the client -- it
    # wasn't anticipated, so it could contain anything (an internal file
    # path, etc.) this app's own established discipline elsewhere already
    # treats as unsafe to expose.
    assert "kaboom" not in resp.text


def test_405_response_lists_every_valid_sibling_method_in_allow_header() -> None:
    """Regression test for a confirmed MEDIUM round-41 audit finding:
    Starlette's own router (routing.py's Router.app()) only ever remembers
    the FIRST route that PARTIALLY matches a request (same path, wrong
    method) while walking its routes in registration order, and that one
    route's own Route.handle() builds the 405's Allow header from ONLY
    its own methods -- with zero awareness of any OTHER route registered
    for the identical path under a different method (this app's own
    routers/pages.py registers GET/PUT/DELETE on /pages/{path:path} as
    three separate decorators, each its own Route object). RFC 7231
    §6.5.5 requires a 405's Allow header to list every method the
    resource genuinely accepts, not just the one route Starlette's
    dispatch happened to pick.

    Uses a throwaway app with three separately-decorated routes sharing
    one path (mirroring routers/pages.py's own real shape exactly), not
    this app's real /pages/{path} route -- isolates the fix's own general
    mechanism from an unrelated, pre-existing routing quirk in THIS app
    (the greedy {path:path} PUT/DELETE route also matching sub-paths like
    /pages/{path}/history for non-GET methods, since :path converters
    match embedded slashes too -- a real but separate routing-precedence
    question, not part of this finding)."""

    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/item/{item_id}")
    def read_item(item_id: str):
        return {"id": item_id}

    @app.put("/item/{item_id}")
    def write_item(item_id: str):
        return {"id": item_id}

    @app.delete("/item/{item_id}")
    def delete_item(item_id: str):
        return None

    client = TestClient(app)

    resp = client.post("/item/1")
    assert resp.status_code == 405
    assert resp.json() == {"detail": "Method Not Allowed"}
    allowed = {m.strip() for m in resp.headers["allow"].split(",")}
    assert allowed == {"GET", "PUT", "DELETE"}


def test_405_from_a_mounted_sub_app_does_not_get_a_misleading_allow_header() -> None:
    """Regression test for a confirmed MEDIUM round-42 audit finding:
    the round-41 fix above (`_allowed_methods_for_request()`) probes
    `request.app.routes` by substituting each candidate method into a
    scratch scope and checking `route.matches()` for `Match.FULL` -- but
    `starlette.routing.Mount.matches()` (confirmed reading its source)
    never even looks at `scope["method"]` for path-based matching at all,
    since a `Mount` delegates ALL method handling to whatever ASGI app
    it wraps. Two independent, layered bugs this fix closes:

    1. `Mount.matches()` MUTATES its own child scope's `root_path` on
       every real dispatch (`Router.app()` applies this via `scope.
       update(child_scope)`, an IN-PLACE mutation of the exact dict
       `request.scope` wraps) -- so by the time a 405 raised from
       WITHIN the mounted sub-app reaches this handler, probing the
       LIVE `request.scope` directly made every route (including the
       `Mount` itself) fail to match anything at all, `Allow` header
       completely absent -- confirmed this is genuinely how this app's
       own real `/static` mount (main.py) behaved before this fix.
    2. Once the `root_path` mutation is corrected for, `Mount.
       matches()` returns `Match.FULL` for EVERY probed method
       indiscriminately (it doesn't discriminate by method at all) --
       naively trusting that would report `Allow: DELETE, GET, HEAD,
       OPTIONS, PATCH, POST, PUT` for a mount that -- per its own
       wrapped `StaticFiles` app -- only genuinely accepts GET/HEAD.
       An actively WRONG `Allow` header is worse than an absent one
       (RFC 7231 §6.5.5 violation either way, but only one of them
       actively misleads a client into believing a method that will
       405 is safe to use).

    Uses a throwaway app with a real `Mount`+`StaticFiles` (mirroring
    this app's own real `/static` mount exactly), not this app's real
    one -- isolates the fix's own general mechanism the same way the
    sibling test above does for the original round-41 finding."""
    import tempfile
    from pathlib import Path

    from starlette.staticfiles import StaticFiles

    app = FastAPI()
    register_exception_handlers(app)

    with tempfile.TemporaryDirectory() as tmpdir:
        (Path(tmpdir) / "file.js").write_text("// hello")
        app.mount("/static", StaticFiles(directory=tmpdir), name="static")

        client = TestClient(app)

        resp = client.post("/static/file.js")
        assert resp.status_code == 405
        # Neither absent NOR (worse) a misleading "every method works" --
        # this app has no generic way to discover StaticFiles's own true
        # accepted-method set through the plain BaseRoute interface, so
        # the honest, non-misleading outcome is no Allow header at all,
        # same as before either round-41 or round-42's own fix.
        assert "allow" not in resp.headers

        # GET must still work completely normally -- this fix must not
        # break the mount's own real, intended functionality.
        get_resp = client.get("/static/file.js")
        assert get_resp.status_code == 200
        assert get_resp.text == "// hello"


def test_405_on_this_apps_own_real_static_mount_has_no_misleading_allow_header(client) -> None:
    """End-to-end companion to the throwaway-app test above -- confirms
    the fix against this app's own REAL `/static` mount (main.py), not
    just an isolated reproduction of the general mechanism."""
    resp = client.post("/static/vendor/cytoscape.min.js")
    assert resp.status_code == 405
    assert "allow" not in resp.headers

    get_resp = client.get("/static/vendor/cytoscape.min.js")
    assert get_resp.status_code == 200


def test_an_unmatched_url_answers_json_and_claims_no_methods(client) -> None:
    """Round 56, and it pins the alternative that was REFUSED rather than the
    route that landed.

    `views.site_root` gave `/` a route. The two obvious generalisations of
    that -- a catch-all `/{path:path}`, or negotiating on `Accept` -- were
    both measured and both rejected, so what needs a guard is the shape of
    everything that is still unmatched:

    - A catch-all makes `POST /typo` a `405 Allow: GET`. That is an `Allow`
      header manufactured for a path no route answers, which is exactly what
      `_route_matches_regardless_of_method` was written in round 42 to stop
      this app from claiming (see the static-mount test above, its sibling).
    - `Accept` negotiation would pull `assets.py`'s dead-attachment 404s into
      HTML, since they come out of the same handler. The JSON API's 404s have
      to stay JSON, so HTML is decided by PATH PREFIX and nothing else.

    Passes without `site_root` too, deliberately: it does not describe that
    route, it describes the boundary around it.
    """
    for method in ("GET", "POST", "PUT", "DELETE"):
        resp = client.request(method, "/no-such-thing")
        assert resp.status_code == 404, f"{method}: {resp.status_code}"
        assert resp.headers["content-type"].startswith("application/json"), method
        assert resp.json()["detail"]
        # No route answers this path for ANY method, so there is nothing
        # honest to put in an Allow header.
        assert "allow" not in resp.headers, f"{method}: {resp.headers.get('allow')}"

    # Asking for HTML does not change the answer -- this is the request an
    # `Accept`-negotiating version would have turned into an HTML page, and
    # it is a real route (assets.py) rather than an unmatched one.
    dead = client.get("/assets/nope.png", headers={"Accept": "text/html"})
    assert dead.status_code == 404
    assert dead.headers["content-type"].startswith("application/json")


def test_request_validation_error_strips_the_location_prefix_for_every_loc_kind() -> None:
    """Regression test for a confirmed round-37 audit finding:
    _handle_validation_error's field-name construction only ever filtered
    out "body" from a pydantic/FastAPI `loc` tuple -- so a body field's
    detail read as the clean "content: ..." this codebase intends, while
    the identical kind of failure on a query/path/header param instead kept
    its location as a literal prefix ("query.limit: ...", "path.id: ...",
    "header.x-custom: ..."). Same information, stripped for one location
    and not the others, for no principled reason -- this app's own
    edit-page JS (routers/views.py's saveWikiPage()) concatenates `detail`
    straight into an alert(), so the inconsistency was directly user-
    visible, not just cosmetic."""

    class Body(BaseModel):
        n: int

    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/body/{item_id}")
    def body_route(
        item_id: int,
        payload: Body,
        limit: int,
        x_custom: Annotated[int, Header()],
    ):
        return {"ok": True}

    client = TestClient(app)

    body_resp = client.post("/body/1", params={"limit": 1}, headers={"x-custom": "1"}, json={"n": "not-an-int"})
    query_resp = client.post("/body/1", params={"limit": "not-an-int"}, headers={"x-custom": "1"}, json={"n": 1})
    path_resp = client.post("/body/not-an-int", params={"limit": 1}, headers={"x-custom": "1"}, json={"n": 1})
    header_resp = client.post("/body/1", params={"limit": 1}, headers={"x-custom": "not-an-int"}, json={"n": 1})

    for resp, expected_field in [
        (body_resp, "n"),
        (query_resp, "limit"),
        (path_resp, "item_id"),
        (header_resp, "x-custom"),  # FastAPI's loc uses the wire header name, not the python param name
    ]:
        assert resp.status_code == 422, resp.text
        detail = resp.json()["detail"]
        assert detail.startswith(f"{expected_field}:"), detail
        # No location kind ("body"/"query"/"path"/"header"/"cookie") must
        # survive into the field name, for any of the four locations.
        for loc_kind in ("body", "query", "path", "header", "cookie"):
            assert not detail.startswith(f"{loc_kind}."), detail


def test_request_validation_error_keeps_a_field_whose_own_name_is_a_location_kind() -> None:
    """Regression test for a confirmed round-47 audit finding: the round-37
    fix above stripped location kinds with a membership filter over the WHOLE
    `loc` tuple, but a location kind is a POSITION, not a reserved word. A
    field whose own name happens to be one of the five was filtered out along
    with the leading tag, leaving nothing, and the detail fell back to the
    `or "request"` default -- naming no field at all, the exact outcome this
    handler exists to prevent.

    Not hypothetical: `CheckLinksRequest.path` (schemas.py) is such a field,
    so `POST /check-links` with a non-string `path` answered "request: Input
    should be a valid string" against this app's real routes."""

    class Body(BaseModel):
        path: str
        body: str
        nested: dict[str, str]

    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/item")
    def item_route(payload: Body, query: int = 1):
        return {"ok": True}

    client = TestClient(app)

    base = {"path": "p", "body": "b", "nested": {}}
    assert client.post("/item", json={**base, "path": 123}).json() == {"detail": "path: Input should be a valid string"}
    assert client.post("/item", json={**base, "body": 123}).json() == {"detail": "body: Input should be a valid string"}
    # The leading tag is still stripped, and a nested path still reports in full.
    assert client.post("/item", params={"query": "x"}, json=base).json()["detail"].startswith("query:")
    nested = client.post("/item", json={**base, "nested": {"path": 1}}).json()["detail"]
    assert nested.startswith("nested.path:"), nested


def test_the_real_check_links_route_names_its_path_field(client) -> None:
    """The live half of the round-47 finding above -- `CheckLinksRequest.path`
    is the field that was being erased, on an endpoint this app's own edit
    screen calls."""
    resp = client.post("/check-links", json={"content": "x", "path": 123})
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("path:"), resp.json()


def test_request_validation_error_strips_pydantics_own_value_error_boilerplate_prefix() -> None:
    """Regression test for a confirmed LOW round-43 audit finding:
    pydantic-core auto-injects a literal "Value error, " prefix onto a
    bare `raise ValueError(...)` from inside a custom `@field_validator`
    (every one of PageWriteRequest's content/message checks in
    schemas.py does exactly this) -- _handle_validation_error's own
    "<field>: <message>" shape used `first.get("msg", ...)` directly, so
    that boilerplate leaked straight into the client-facing `detail`
    string (e.g. "content: Value error, content must not contain control
    characters..."), contradicting this handler's own documented goal of
    a clean shape and duplicating the field name already supplied
    separately by the "<field>: " half. Uses a throwaway app with its own
    custom field_validator (mirroring PageWriteRequest's own shape
    exactly), not this app's real /pages route -- isolates the fix's own
    general mechanism the same way the sibling test above does for the
    round-37 finding."""

    class Body(BaseModel):
        name: str

        @field_validator("name")
        @classmethod
        def _name_must_not_be_empty(cls, value: str) -> str:
            if not value:
                raise ValueError("name must not be empty")
            return value

    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/item")
    def item_route(payload: Body):
        return {"ok": True}

    client = TestClient(app)

    resp = client.post("/item", json={"name": ""})
    assert resp.status_code == 422
    # The clean shape this handler documents -- NOT "name: Value error, ...".
    assert resp.json() == {"detail": "name: name must not be empty"}
    assert "Value error" not in resp.json()["detail"]

    # A built-in pydantic constraint (never carries the "Value error, "
    # prefix at all) must be completely unaffected by the fix.
    resp2 = client.post("/item", json={"name": 123})
    assert resp2.status_code == 422
    assert "Value error" not in resp2.json()["detail"]


def test_a_storage_access_failure_does_not_put_the_servers_path_in_the_response(tmp_path) -> None:
    """This HTTP surface has no authentication, so a 500 body reaches anyone
    who can reach the port. `StorageAccessError` is raised with whatever the
    storage layer was touching, which for a directory walk is an ABSOLUTE
    server path -- so one unreadable subdirectory answered `GET /pages` with
    the deployment's filesystem layout, while the message beside it said "see
    server logs".

    `StorageMisconfiguredError` already withheld its detail exactly this way,
    which is what made the difference visible."""
    import os

    from moziwiki.config import Settings, get_settings
    from moziwiki.dependencies import _local_storage
    from moziwiki.main import app

    root = tmp_path / "wiki"
    (root / "locked").mkdir(parents=True)
    (root / "page.md").write_text("x\n", encoding="utf-8")

    _local_storage.cache_clear()
    app.dependency_overrides[get_settings] = lambda: Settings(root=root, history_dirname=".srcs")
    (root / "locked").chmod(0o000)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            for url in ("/pages", "/graph", "/external-changes", "/ambiguous-targets"):
                response = client.get(url)
                assert response.status_code == 500, url
                assert str(root) not in response.text, url
                assert os.sep + "locked" not in response.text, url
                assert "see server logs" in response.json()["detail"], url
    finally:
        (root / "locked").chmod(0o755)
        app.dependency_overrides.clear()
        _local_storage.cache_clear()


def test_composition_twin_error_is_a_409_that_does_not_echo_the_offending_sibling() -> None:
    """`CompositionTwinError` (round 47) is registered in
    `_SIMPLE_DETAIL_HANDLERS`, whose handler is a bare
    `{"detail": str(exc)}` -- so the whole message has to be safe to hand an
    unauthenticated caller, and useful to it.

    409 rather than 412 for the reason `DestinationExistsError` beside it
    already gives: the client stated no expectation that turned out false,
    and no `If-Match` value would make the write succeed -- the collision is
    with a DIFFERENT path.

    RENAMED in round 47's second pass. This was called
    `..._whose_detail_names_no_server_path`, a name promising a property its
    body never checked: the only assertion is the one below, that the
    SIBLING's rel path is withheld, and no assertion looked for a server path
    at all. The premise could not fire here either -- this test constructs the
    exception itself and hands it two rel paths, so an absolute path was never
    a possible outcome. The server-path property is real and now has its own
    test (below), driven through the storage layer where the substitution
    that would break it could actually happen."""
    app = FastAPI()
    register_exception_handlers(app)

    asked = unicodedata.normalize("NFC", "회의.md")
    on_disk = "notes/" + unicodedata.normalize("NFD", "회의.md")

    @app.get("/twin")
    def twin():
        raise CompositionTwinError(asked, on_disk)

    resp = TestClient(app, raise_server_exceptions=False).get("/twin")

    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert asked in detail
    assert "notes/" not in detail, (
        "the offending sibling renders pixel-identically to what the caller sent, so printing "
        "it reads as 'X collides with X' -- it belongs in the log, not the response"
    )
    assert "NFD" in detail, "the normal form the existing file is stored in IS the actionable half"


def test_a_composition_twin_refusal_does_not_put_the_servers_path_in_the_response(tmp_path) -> None:
    """The property the test above only claimed in its name -- given a real
    test in round 47's second pass, at the layer where it can actually break.

    This HTTP surface has no authentication, so a 409 body reaches anyone who
    can reach the port. `_SIMPLE_DETAIL_HANDLERS` renders `str(exc)` verbatim,
    and the two arguments the storage gate passes are `rel_path` and the
    sibling's rel path -- both relative. Its sibling
    `test_a_storage_access_failure_does_not_put_the_servers_path_in_the_response`
    above exists because `StorageAccessError` was once raised with the
    ABSOLUTE path a directory walk was touching, and the gate here has both
    absolute paths in scope (`page_path`, `page_path.parent`, `self.root`);
    handing either one to the exception instead is a one-word edit that
    nothing else would notice.

    Driven through the real router, real storage and the real gate, with the
    twin supplied through the `_directory_entry_names()` seam -- macOS/APFS
    folds Unicode composition, so the collision cannot be staged on disk on
    the machine this is developed on (see `tests/test_local_storage.py`'s
    composition-twin section header)."""
    from moziwiki.config import Settings, get_settings
    from moziwiki.dependencies import _local_storage
    from moziwiki.main import app
    from moziwiki.storage import local as local_storage

    root = tmp_path / "wiki"
    (root / "notes").mkdir(parents=True)
    on_disk = unicodedata.normalize("NFD", "회의.md")
    asked = unicodedata.normalize("NFC", "회의.md")
    real = local_storage._directory_entry_names

    def listing_with_the_twin(directory):
        names = real(directory)
        return [*names, on_disk] if directory == root / "notes" else names

    _local_storage.cache_clear()
    app.dependency_overrides[get_settings] = lambda: Settings(root=root, history_dirname=".srcs")
    local_storage._directory_entry_names = listing_with_the_twin
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.put(f"/pages/notes/{asked}", json={"content": "meeting\n"})

        assert response.status_code == 409
        detail = response.json()["detail"]
        assert str(root) not in response.text
        assert str(tmp_path) not in response.text
        quoted = detail.split("'", 2)[1]
        assert quoted == f"notes/{asked}", (
            "the path the message quotes must be the client's own REL path, exactly -- an "
            "absolute one publishes the deployment's filesystem layout to an unauthenticated "
            f"caller; got {quoted!r}"
        )
    finally:
        local_storage._directory_entry_names = real
        app.dependency_overrides.clear()
        _local_storage.cache_clear()


def test_composition_twin_error_says_move_when_that_is_what_was_attempted() -> None:
    """One message, two verbs. `write_page` and `move_page` share the gate
    but not the operation, and "Cannot create" on a `POST .../move` sends the
    caller looking at the wrong request."""
    assert str(CompositionTwinError("a.md", "b.md", operation="move")).startswith("Cannot move to 'a.md'")
    assert str(CompositionTwinError("a.md", "b.md")).startswith("Cannot create 'a.md'")


def test_the_unhandled_500_is_the_same_representation_on_head_as_on_get() -> None:
    """Regression test for a confirmed round-49 audit finding, and the pair of
    claims it broke.

    `HeadAsGetMiddleware`'s class docstring states its contract as RFC 7231
    §4.3.2: a HEAD response keeps the SAME headers a GET would have had, only
    the body is omitted. Its own `except Exception` fallback broke that -- it
    sent a `PlainTextResponse("Internal Server Error", 500)` it built itself,
    so a HEAD carried `text/plain; charset=utf-8` / `content-length: 21` where
    the same GET carried `application/json` / 34. And this module's own
    comment on `_handle_unmapped_exception` claims that registering a handler
    for `Exception` buys "this app's usual `{"detail": ...}` JSON instead of
    `ServerErrorMiddleware`'s bare `text/plain` fallback" -- which for a HEAD
    request bought nothing at all, because Starlette installs that handler on
    `ServerErrorMiddleware`, ABOVE the middleware, using its own un-wrapped
    `send`.

    Wired exactly the way `main.py` wires it (`add_middleware` then
    `register_exception_handlers`), because the whole finding is about which
    of those two ends up above the other."""
    from moziwiki.routing import HeadAsGetMiddleware

    app = FastAPI()
    app.add_middleware(HeadAsGetMiddleware)
    register_exception_handlers(app)

    @app.get("/boom")
    def boom() -> dict:
        # Any unmapped exception raised from inside a route function, which
        # -- per errors.py's corrected catch-all comment and the test below
        # -- is the shape this handler can actually answer: nothing has been
        # sent yet. (This comment used to name assets.py's FileResponse
        # TOCTOU RuntimeError as the trigger; round 52 measured that it
        # cannot occur, and that the exception which really does occur there
        # arrives after the response has started.)
        raise RuntimeError("something unanticipated")

    with TestClient(app, raise_server_exceptions=False) as client:
        get = client.get("/boom")
        head = client.head("/boom")

    assert get.status_code == 500
    assert get.json() == {"detail": "Internal server error"}

    assert head.status_code == 500
    # The body is the only thing HEAD may drop.
    assert head.content == b""
    assert head.headers["content-type"] == get.headers["content-type"]
    assert head.headers["content-length"] == get.headers["content-length"]


# -- round 52 ---------------------------------------------------------------


def test_a_live_file_collision_is_a_conflict_and_not_a_server_error() -> None:
    """Regression test for a confirmed round-52 audit finding.

    `LiveFileChangedError` is round 51's data-loss guard firing correctly:
    another program (Obsidian, rsync, a sync client) saved the page between
    this request's capture of the live file and its rename, so the write is
    REFUSED and the other program's edit survives. It subclasses
    `StorageCorruptionError`, which is in `_SIMPLE_DETAIL_HANDLERS` at 500,
    and it had no row of its own -- so Starlette's MRO lookup answered every
    one of those refusals `500 Internal Server Error`. Measured before the
    fix through this same throwaway app: 500, carrying the guard's own
    detail.

    That is wrong by errors.py's own stated rule, which the class's docstring
    had already written out: a conflict the SERVER discovered on its own,
    with no client expectation to have been wrong about, is a 409 -- exactly
    like `DestinationExistsError` and `CompositionTwinError`. It is also
    wrong in operation. A browser save colliding with an Obsidian save is an
    ordinary event in the deployment SPEC §4.5 describes, and 500 is what a
    reverse proxy logs as a server fault, what uptime monitoring counts as
    downtime, and the status a retry-on-5xx client is most likely to retry --
    against a write the server deliberately refused.

    The `StorageCorruptionError` row is asserted alongside it, because the
    two rows overlap and the whole point is which one wins."""
    from moziwiki.storage.exceptions import LiveFileChangedError, StorageCorruptionError

    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/collide")
    def collide() -> dict:
        raise LiveFileChangedError("p.md", "another program saved this page while your edit was being written")

    @app.get("/corrupt")
    def corrupt() -> dict:
        raise StorageCorruptionError("q.md", "the .srcs file is not readable")

    with TestClient(app, raise_server_exceptions=False) as client:
        collision = client.get("/collide")
        corruption = client.get("/corrupt")

    assert collision.status_code == 409, "the refusal is a conflict, not a server error"
    assert collision.json() == {
        "detail": (
            "The file for 'p.md' changed on disk mid-operation: another program saved this page "
            "while your edit was being written"
        ),
    }, "and the guard's own message still reaches the client unchanged"

    # The base class keeps its 500: this is a subclass row winning an MRO
    # lookup, not a re-mapping of storage corruption in general. Its own
    # detail is asserted too, so this cannot be satisfied by the catch-all
    # (which also answers 500, but with a fixed body).
    assert corruption.status_code == 500
    assert corruption.json() == {"detail": "Storage for 'q.md' appears corrupted: the .srcs file is not readable"}


def test_the_simple_handler_rows_are_resolved_by_mro_and_not_by_registration_order() -> None:
    """The property the `LiveFileChangedError` row depends on, pinned.

    `_SIMPLE_DETAIL_HANDLERS` now contains a type and one of its own
    subclasses with DIFFERENT statuses. That only works because Starlette
    resolves a handler by walking the raised exception's MRO
    (`ExceptionMiddleware._lookup_exception_handler`), so the most specific
    registered class wins wherever it sits in the tuple. Both the "first row
    wins" and the "last row wins" readings are wrong, and either one would
    invite reordering the tuple as a fix for something.

    Driven with the rows deliberately registered in the order that would
    break each wrong reading in turn."""
    from fastapi.responses import JSONResponse

    from moziwiki.storage.exceptions import LiveFileChangedError, StorageCorruptionError

    rows = {StorageCorruptionError: 500, LiveFileChangedError: 409}
    for order in ([StorageCorruptionError, LiveFileChangedError], [LiveFileChangedError, StorageCorruptionError]):
        app = FastAPI()
        for exc_type in order:
            app.add_exception_handler(
                exc_type,
                lambda request, exc, code=rows[exc_type]: JSONResponse(status_code=code, content={"detail": str(exc)}),
            )

        @app.get("/collide")
        def collide() -> dict:
            raise LiveFileChangedError("p.md", "another program saved this page")

        with TestClient(app, raise_server_exceptions=False) as client:
            names = [t.__name__ for t in order]
            assert client.get("/collide").status_code == 409, f"subclass must win in registration order {names}"


def test_the_catch_all_cannot_answer_an_asset_that_vanishes_after_the_headers_go_out() -> None:
    """Regression test for a confirmed round-52 audit finding: the two
    comments (errors.py's catch-all and routing.py's `HeadAsGetMiddleware`)
    that named "assets.py's own documented FileResponse TOCTOU RuntimeError"
    as this handler's concrete trigger. Both halves of that were false, and
    this pins both corrections.

    (1) The RuntimeError is unreachable. Starlette raises it only inside
    `if self.stat_result is None:`, and `get_asset()` always passes the
    `stat_result` it already took -- deliberately, per its own comment. So
    the branch that raises it is dead in this app.

    (2) The exception that really fires is a `FileNotFoundError` from the
    `anyio.open_file` inside `FileResponse._handle_simple`, which runs AFTER
    that method has sent `http.response.start`. The handler is invoked and
    logs, but `ServerErrorMiddleware` only sends a handler's response `if not
    response_started`, so none of it reaches the wire: the client gets a
    `200 OK` promising `content-length` bytes and receives none.

    HEAD is asserted too, because it is the case a reader would expect to be
    exempt: Starlette's `send_header_only` short-circuit would skip the open
    entirely, but this app's own `HeadAsGetMiddleware` has already rewritten
    the method to GET by then, so the file is opened there as well.

    Fails rather than hangs without the corrections: the assertions are on a
    completed response."""
    import inspect
    import tempfile
    from pathlib import Path

    import anyio
    import starlette.responses

    from moziwiki.config import Settings, get_settings
    from moziwiki.dependencies import _local_storage
    from moziwiki.main import app as real_app
    from moziwiki.routers.assets import get_asset

    source = inspect.getsource(get_asset)
    assert "stat_result=stat_result," in source, "the dead-branch half of the correction"

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "wiki"
        (root / "attachments").mkdir(parents=True)
        asset = root / "attachments" / "a.png"
        asset.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 4000)

        real_open = starlette.responses.anyio.open_file

        async def unlink_then_open(*args, **kwargs):
            asset.unlink(missing_ok=True)
            return await real_open(*args, **kwargs)

        _local_storage.cache_clear()
        real_app.dependency_overrides[get_settings] = lambda: Settings(root=root, history_dirname=".srcs")
        starlette.responses.anyio.open_file = unlink_then_open
        try:
            with TestClient(real_app, raise_server_exceptions=False) as client:
                get = client.get("/assets/attachments/a.png")
                asset.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 4000)
                head = client.head("/assets/attachments/a.png")
        finally:
            starlette.responses.anyio.open_file = real_open
            real_app.dependency_overrides.clear()
            _local_storage.cache_clear()
        assert anyio.open_file is not unlink_then_open

    for label, response in (("GET", get), ("HEAD", head)):
        assert response.status_code == 200, f"{label}: the status was decided before the file was opened"
        assert response.headers["content-length"] == "4008", label
        assert response.content == b"", f"{label}: and no body follows it"
