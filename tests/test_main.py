"""Process-startup-level tests for moziwiki.main -- things that can only be
observed by actually importing the module fresh in a new process, not by
calling into an already-imported moziwiki.main from within this test
suite's own process (Python only ever runs a module's top-level code once
per process, and that already happened importing moziwiki.main.app for
every other test file here)."""

import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest


def test_bad_env_var_fails_fast_at_import_not_lazily_on_first_request() -> None:
    """Regression test for a confirmed round-6 audit finding: `Settings`
    (and its `history_dirname`/`root` validators) used to only ever be
    constructed lazily, on whichever request first happened to hit a route
    that depends on it via FastAPI's `Depends` chain -- `moziwiki.main`
    never called `get_settings()` itself. So a bad `WIKI_*` env var didn't
    fail at process start: `/health` reported 200 the whole time, and only
    the first *real* request 500'd, with no indication anywhere of the
    actual misconfigured env var short of reading a traceback. `main.py`
    now calls `get_settings()` at import time specifically so this fails
    immediately and loudly instead."""
    env = {**os.environ, "WIKI_HISTORY_DIRNAME": "not-hidden"}
    result = subprocess.run(
        [sys.executable, "-c", "import moziwiki.main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "history_dirname" in result.stderr


def test_valid_env_var_imports_cleanly() -> None:
    """Regression guard: the fail-fast fix above must not break the normal
    (unconfigured / valid WIKI_ROOT) startup path."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("WIKI_")}
    result = subprocess.run(
        [sys.executable, "-c", "import moziwiki.main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_file_shaped_wiki_root_fails_fast_at_import_not_lazily_on_first_request(tmp_path: Path) -> None:
    """Regression test for a confirmed MEDIUM round-39 audit finding: the
    round-6 fix above (get_settings() called eagerly at import time) only
    ever validates the STRING form of WIKI_ROOT/WIKI_HISTORY_DIRNAME
    (empty, control characters, etc.) -- it never touches the filesystem
    at all. The actual usability checks (LocalFileStorage._check_root_is_usable/
    _check_history_dir_is_usable) used to run only LAZILY, from
    _normalize_rel_path()/list_page_paths() -- i.e. on the FIRST real
    page-related request -- so WIKI_ROOT pointing at a plain FILE instead
    of a directory reproduced the exact failure shape the round-6 fix's
    own comment claims is already eliminated: the process started up
    cleanly, /health reported 200 the whole time, and only the first real
    route 500'd. main.py now also calls LocalFileStorage.check_usable()
    eagerly, right after get_settings(), closing this filesystem-shaped
    gap the same way round 6 closed the string-shaped one."""
    bad_root = tmp_path / "wiki_root_is_a_file"
    bad_root.write_text("not a directory\n")

    env = {**os.environ, "WIKI_ROOT": str(bad_root)}
    result = subprocess.run(
        [sys.executable, "-c", "import moziwiki.main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "not a directory" in result.stderr


def test_dangling_symlink_wiki_root_fails_fast_at_import_not_lazily_on_first_request(tmp_path: Path) -> None:
    """Companion to the test above: the identical failure shape for a
    dangling WIKI_ROOT symlink (an unmounted backing volume going away --
    a realistic operational event for this module's own documented
    Dropbox/JuiceFS-style mounts, not a contrived one)."""
    dangling = tmp_path / "wiki_root_link"
    dangling.symlink_to(tmp_path / "does-not-exist")

    env = {**os.environ, "WIKI_ROOT": str(dangling)}
    result = subprocess.run(
        [sys.executable, "-c", "import moziwiki.main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "misconfigured" in result.stderr.lower()


def test_wiki_root_that_does_not_exist_yet_still_imports_cleanly(tmp_path: Path) -> None:
    """Regression guard for the fix above: a brand-new WIKI_ROOT that
    doesn't exist YET is the normal, supported first-run state (every
    write path creates it via mkdir(parents=True)) -- the new eager
    check_usable() call must not treat "doesn't exist" the same as
    "exists but is the wrong kind of thing"."""
    env = {**os.environ, "WIKI_ROOT": str(tmp_path / "brand-new-root")}
    result = subprocess.run(
        [sys.executable, "-c", "import moziwiki.main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_static_directory_has_no_untracked_files() -> None:
    """Regression test for a confirmed round-12 audit finding:
    `moziwiki/static/` (including the vendored `cytoscape.min.js` the graph
    view's `<script>` tag hard-codes a path to) was entirely untracked by
    git (`git status` showed it as `??`), while `main.py`'s
    `app.mount("/static", StaticFiles(...))` -- a hard, import-time
    dependency on that directory existing (`StaticFiles` defaults
    `check_dir=True`, which raises a bare `RuntimeError` at import time,
    before uvicorn even starts serving, if the directory is missing) -- was
    itself only a pending working-tree change. Individually harmless
    (neither was in any commit yet), but combining and pushing them without
    separately remembering `git add moziwiki/static/` (invisible to
    `git add -u`/`git commit -a` precisely because it's untracked) would
    break every fresh clone/CI checkout of this branch at process startup.

    Doesn't actually `git clone` the repo the way this file's other
    process-startup tests do (a clone only ever sees committed history, and
    at the time this bug was found HEAD didn't have the `/static` mount
    line yet either -- cloning HEAD wouldn't reproduce a bug that's about
    what happens once the *pending* changes are committed together).
    Instead asserts the actual condition that would let this regress again:
    no untracked files left anywhere under `moziwiki/static/`.

    Since round 56 this directory has the STRONGER of the two dependencies
    described below as well, not just the mount's directory check:
    `wiki.css` moved here out of `moziwiki/templates/`, and `templating.py`
    `read_text()`s that ONE FILE at module scope. A missing directory is
    caught by `check_dir=True`; a missing or untracked single file inside it
    is not, and an untracked one is indistinguishable from a committed one
    in the working tree this suite runs against -- green here, and
    `FileNotFoundError` at import on every fresh clone."""
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        ["git", "status", "--porcelain", "src/moziwiki/moziwiki/static"],  # noqa: S607 -- "git" via $PATH is intentional here
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    untracked = [line for line in result.stdout.splitlines() if line.startswith("??")]
    assert not untracked, f"untracked files under moziwiki/static/ (git add them): {untracked}"


def test_templates_directory_has_no_untracked_files() -> None:
    """The same guard as the one above, one directory over, for the
    directory that has the STRONGER import-time dependency of the two.

    `moziwiki/static/` is mounted, and `StaticFiles(check_dir=True)` fails
    at import if the directory is missing -- that is what the guard above
    exists for. `moziwiki/templates/` is worse: `templating.py` does not
    depend on the directory, it depends on INDIVIDUAL FILES, each
    `read_text()` at module scope -- eight of them here (`office.css` and
    seven under `js/`), plus `wiki.css`, which round 56 moved next door to
    `moziwiki/static/`. A directory-level check cannot see a single missing
    one, in either directory.

    The failure mode is the one that makes this worth a test rather than a
    convention: a new template asset is read by `templating.py`, rendered
    into every response, and covered by passing tests -- all from the
    working tree, where an untracked file is indistinguishable from a
    committed one. `git add -u` and `git commit -a` both skip it precisely
    because it is untracked. The suite stays green for the author and every
    fresh clone raises `FileNotFoundError` at import, before uvicorn binds
    a port.

    Found in round 56 while adding `js/backlinks.js` -- the ninth such file
    -- by noticing that `static/` and `tests/` each had a guard and the
    directory between them did not."""
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        ["git", "status", "--porcelain", "src/moziwiki/moziwiki/templates"],  # noqa: S607 -- "git" via $PATH is intentional here
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    untracked = [line for line in result.stdout.splitlines() if line.startswith("??")]
    assert not untracked, f"untracked files under moziwiki/templates/ (git add them): {untracked}"


def test_tests_directory_has_no_untracked_files() -> None:
    """Regression test for a confirmed round-13 audit finding: this very
    file (`tests/test_main.py`) and `tests/test_errors.py` were themselves
    untracked by git (`git log --all -- tests/test_main.py
    tests/test_errors.py` returned nothing -- never part of any commit, on
    any branch), despite encoding regression-test coverage for three
    previously-confirmed audit findings: the round-6 empty-`WIKI_ROOT`
    fail-fast test above, the round-9 `ResponseValidationError` handler
    test in `test_errors.py`, and the round-12 `moziwiki/static/`
    git-tracking test above. The exact same class of gap round 12 fixed
    for a runtime asset (`moziwiki/static/`) -- except here it's
    regression-test coverage itself: a routine commit of the working
    tree's other changes (`git commit -a`/`git add -u`, both of which skip
    untracked files) would leave all three protections silently absent
    from history, with nothing signaling the gap -- no test-collection
    error, no CI failure, the files simply wouldn't exist in a fresh
    clone."""
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        ["git", "status", "--porcelain", "tests"],  # noqa: S607 -- "git" via $PATH is intentional here
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    untracked = [line for line in result.stdout.splitlines() if line.startswith("??")]
    assert not untracked, f"untracked files under tests/ (git add them): {untracked}"


def test_no_office_document_is_tracked_in_this_repository() -> None:
    """Regression test for a confirmed round-56 audit finding: five scratch
    files from round 51's `office.py` cost measurements -- `r51_tp.docx`,
    `r51_t60.docx`, `r51_t80.docx`, `r51_t110.docx` and `r51_idx.xlsx` --
    were committed to the REPOSITORY ROOT by `e3c4e0c`, whose message never
    mentions them. They are hand-built adversarial shapes, not documents:
    110 paragraphs of filler, single tables of 60/80/110 rows, and a
    1,495-byte workbook carrying a 512-KiB `xl/_rels/workbook.xml.rels`.
    Their measurements survive as numbers in `office.py`'s constant
    comments; the files themselves were read by nothing -- no test, no
    tool, no packaging or container manifest -- and no `git add -u` would
    ever have removed them again.

    The property asserted is the stronger one, and it is true of this
    repository BY CONSTRUCTION today rather than by luck: not "those five
    are gone" but "no `.docx`/`.xlsx`/`.doc`/`.xls` is tracked at all."
    Every Office fixture this suite uses is built at run time from
    `zipfile` and hand-written OOXML in `tests/test_office_preview.py` --
    that file's own docstring explains why (a zip bomb, a part declaring a
    DTD, a member that runs past the read cap are shapes no well-behaved
    writer produces) -- and the vault the demo attachments live in is
    `wiki_data/`, which `.gitignore` excludes. So the count is zero, and a
    guard on zero names whatever arrives next instead of being tuned to the
    five that arrived this time.

    This is deliberately NOT a `.gitignore` rule. Ignoring the extensions
    would hide the next stray binary from `git status` -- the one signal
    that would otherwise show it -- and would leave a rule needing `-f` to
    override on the day a small committed corpus is genuinely wanted. If
    that day comes, this test is the thing to AMEND in that same commit,
    naming the corpus it now permits. Deleting it instead throws away the
    only mechanism that noticed."""
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        ["git", "ls-files", "-z"],  # noqa: S607 -- "git" via $PATH is intentional here
        cwd=repo_root,
        capture_output=True,
        timeout=30,
        check=True,
    )
    tracked = [PurePosixPath(name) for name in result.stdout.decode("utf-8").split("\0") if name]
    assert tracked, "git ls-files listed nothing -- the guard would pass for the wrong reason"
    office_documents = sorted(
        path.as_posix() for path in tracked if path.suffix.lower() in {".docx", ".xlsx", ".doc", ".xls"}
    )
    assert office_documents == [], (
        "Office documents are tracked by git: "
        f"{office_documents}. Every fixture in tests/test_office_preview.py is built with "
        "zipfile at run time and the vault is gitignored, so these are strays -- git rm them. "
        "If a committed corpus is actually intended, amend THIS test in the same commit."
    )


def test_naming_allowed_hosts_does_not_reject_every_request_that_carries_an_origin(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Regression test for a confirmed round-47 audit finding: `mount_mcp`
    passed the parsed `WIKI_MCP_ALLOWED_HOSTS` list as the SDK's
    `allowed_origins` too. A `Host` is `host[:port]`; an RFC 6454 `Origin` is
    `scheme://host[:port]`, matched by exact string -- so a bare host could
    never match one, and setting the variable at all (the documented way to
    turn this protection on) answered 403 to every request carrying an Origin,
    with no configuration value that could allow it.

    Both directions are asserted: an Origin naming a LISTED host must get
    through, and an unlisted one must still be refused -- otherwise "fixed"
    could mean the check was quietly turned off."""
    import asyncio

    import httpx2
    from fastapi import FastAPI

    from moziwiki.config import get_settings
    from moziwiki.dependencies import _local_storage
    from moziwiki.main import mcp_session_manager, mount_mcp

    monkeypatch.setenv("WIKI_ROOT", str(tmp_path / "wiki"))
    get_settings.cache_clear()
    _local_storage.cache_clear()
    token = "test-token"

    async def probe(origin: str) -> int:
        app = FastAPI()
        mount_mcp(app, token, "wiki.example.internal")
        async with mcp_session_manager():
            http = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://wiki.example.internal",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json, text/event-stream",
                    "Origin": origin,
                },
            )
            return (await http.post("/mcp/", json={})).status_code

    try:
        assert asyncio.run(probe("https://wiki.example.internal")) != 403, "a listed host's own origin must pass"
        assert asyncio.run(probe("http://wiki.example.internal")) != 403, "...over plain http too"
        assert asyncio.run(probe("https://evil.example")) == 403, "an unlisted origin must still be refused"
    finally:
        get_settings.cache_clear()
        _local_storage.cache_clear()


def test_health_does_not_do_its_file_read_on_the_event_loop(tmp_path: Path, monkeypatch) -> None:
    """Regression test for a confirmed round-49 audit finding: `health()` was
    declared `async def` while calling `read_snapshot_status()`, which is
    blocking filesystem I/O (`Path.read_text`). FastAPI hands a sync route to
    the threadpool and runs a coroutine route ON the event loop, so `/health`
    was the one route in this app that paid for a slow `WIKI_ROOT` with the
    whole loop rather than with one request -- and it is precisely the route a
    load balancer or uptime monitor hits on a timer, against a deployment
    shape (a Dropbox/FUSE/network root) that `storage/local.py`,
    `StorageAccessError` and `config.py` all treat as ordinary.

    Asserted as the observable property, not just as `def` vs `async def`: an
    unrelated request issued while the probe's read is stalled must not wait
    for it. Fails (it does not hang) if the route goes back to `async def` --
    the unrelated request then returns only after the full stall.
    """
    import asyncio
    import inspect
    import time

    import httpx2

    from moziwiki import main as wiki_main
    from moziwiki import templating
    from moziwiki.config import Settings, get_settings
    from moziwiki.dependencies import _local_storage

    root = tmp_path / "wiki"
    root.mkdir()
    (root / "a.md").write_text("hello\n", encoding="utf-8")
    settings = Settings(root=root, history_dirname=".srcs")

    _local_storage.cache_clear()
    wiki_main.app.dependency_overrides[get_settings] = lambda: settings
    # `base.html`'s snapshot banner calls get_settings() directly (it is a
    # Jinja global, so it cannot use Depends) -- same reason conftest's
    # `client` fixture patches this too.
    monkeypatch.setattr(templating, "get_settings", lambda: settings)

    stall = 1.0
    real_read = wiki_main.read_snapshot_status

    def stalled_read(*args: object, **kwargs: object) -> object:
        """Stands in for a network/FUSE root that hangs on one read."""
        time.sleep(stall)
        return real_read(*args, **kwargs)

    monkeypatch.setattr(wiki_main, "read_snapshot_status", stalled_read)

    async def race() -> float:
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=wiki_main.app),
            base_url="http://wiki.test",
        ) as http:
            started = time.perf_counter()

            async def probe() -> int:
                return (await http.get("/health")).status_code

            async def unrelated() -> tuple[int, float]:
                # Well inside the stall, so it is issued while the probe's
                # read is still in flight.
                await asyncio.sleep(stall / 4)
                status = (await http.get("/pages")).status_code
                return status, time.perf_counter() - started

            health_status, (pages_status, elapsed) = await asyncio.gather(probe(), unrelated())
            assert health_status == 200
            assert pages_status == 200
            return elapsed

    try:
        elapsed = asyncio.run(race())
    finally:
        wiki_main.app.dependency_overrides.clear()
        _local_storage.cache_clear()

    assert elapsed < stall / 2, (
        f"an unrelated request waited {elapsed:.2f}s for /health's stalled {stall:.2f}s read -- "
        "the event loop was blocked"
    )
    assert not inspect.iscoroutinefunction(wiki_main.health), (
        "/health does blocking file I/O; as `async def` it runs on the event loop"
    )


def test_the_page_view_bounds_transclusion_fan_out(client, tmp_path: Path) -> None:
    """Regression test for a confirmed HIGH round-49 audit finding: the page
    view called `render.embed_context(...)` with no `max_expansions`, so
    transclusion had no BREADTH bound at all on the one reader-facing route.
    `MAX_EMBED_DEPTH` bounds depth and the cycle stack rules out repetition,
    but A embeds B n times, B embeds C n times, C embeds D n times is n**3
    distinct expansions with no key ever repeating -- measured through this
    same fixture at n=32, a four-file vault of 678 bytes answered 200 with a
    1.5 MB body after 5.8 s of CPU, and it is cubic, in the single process
    that serves every page of the wiki. The orphan scan has passed
    `_MAX_ORPHAN_EMBED_EXPANSIONS` since round 46; this path passed nothing.

    Fails rather than hangs without the fix: n=16 is 4,368 expansions, which
    the unbounded version answers 200 to in well under a second -- the
    assertion below is on the status code, not on a clock.

    The ceiling is pinned as an ABSOLUTE number, not as one derived from the
    constant it pins, and both sides of it are exercised: a page just under it
    must still render whole.

    The constant moved to `render_inputs` when the editor's live preview
    became a second renderer, and the assertion below grew a second half with
    it: **both routes must spend the same budget.** They now do so by reading
    one name, which is the point -- two caps, however carefully chosen, make a
    preview that can succeed on a document the page view then refuses (or the
    reverse), and a preview that disagrees with the page is the one failure
    the whole endpoint exists to rule out. `POST /preview` is exercised
    against the same fan-out below, and has to answer 422 as well."""
    from moziwiki import render_inputs
    from moziwiki.routers import views, wiki

    assert render_inputs.MAX_EMBED_EXPANSIONS == 1000

    # Read out of the two functions' own source, not called with a stub: what
    # has to hold is that neither route reaches for a number of its own.
    import inspect as _inspect

    for module, function in ((views, views.view_page), (wiki, wiki.preview)):
        source = _inspect.getsource(function)
        assert "MAX_EMBED_EXPANSIONS" in source, f"{function.__name__} does not spend the shared budget"
        assert module.MAX_EMBED_EXPANSIONS is render_inputs.MAX_EMBED_EXPANSIONS

    root = tmp_path / "wiki"
    root.mkdir(parents=True, exist_ok=True)

    # 16 + 16**2 + 16**3 = 4,368 expansions out of 342 bytes of markdown.
    for name, target in (("A", "B"), ("B", "C"), ("C", "D")):
        (root / f"{name}.md").write_text(f"![[{target}]]\n" * 16, encoding="utf-8")
    (root / "D.md").write_text("leaf\n", encoding="utf-8")

    refused = client.get("/wiki/A.md")
    assert refused.status_code == 422, "an unbounded fan-out must be refused, not rendered"
    assert "1000" in refused.text

    # Just under the ceiling, flat: 999 expansions of one small note, which is
    # a legitimate (if large) index page and must still render.
    (root / "Leaf.md").write_text("leaf text\n", encoding="utf-8")
    (root / "Index.md").write_text("![[Leaf]]\n" * 999, encoding="utf-8")
    allowed = client.get("/wiki/Index.md")
    assert allowed.status_code == 200
    assert allowed.text.count("leaf text") >= 999

    # The same two documents through the editor's preview, which renders
    # unsaved content and must therefore reach the identical verdict.
    fanned_out = "![[A]]\n"
    assert client.post("/preview", json={"content": fanned_out, "path": "Draft.md"}).status_code == 422
    under = client.post("/preview", json={"content": "![[Leaf]]\n" * 999, "path": "Draft.md"})
    assert under.status_code == 200
    assert under.json()["html"].count("leaf text") >= 999


def test_exactly_one_endpoint_accepts_an_upload(client) -> None:
    """SPEC section 4.10 D11 said "v1 has no upload", and this test used to
    assert that nothing anywhere took a file. **D11 was reversed on
    2026-08-31** and this became its opposite -- with the same job.

    The reason D11 gave was never tidiness: this HTTP surface has no
    authentication, so an upload route on it is an unauthenticated byte sink.
    That is still true, which is why the reversal did not delete this guard.
    What changed was the comparison -- `PUT /pages/{path}` has always been
    anonymous, so "anyone who can reach this app can put bytes in the vault"
    was already the posture -- and the one genuinely new risk (D10: an
    attachment has no history, so an overwrite destroys it) is designed out
    in `store_asset`, not accepted. See `Settings.allow_upload`.

    So what has to be pinned is no longer an absence but a SHAPE: exactly one
    route takes bytes, it is the one that was argued for, and the three
    bounds it was given are all still on it. A second upload appearing
    somewhere else -- the views surface, say, where an upload FORM would
    naturally land -- is exactly as much of a decision as the first one was,
    and must fail here rather than pass unnoticed.

    Pinned the way this repo pins other structural facts (see
    `test_tool_surface_exposes_no_unconditional_write`): a decision nothing
    asserts is a decision the next person re-litigates by accident.

    Walks the ROUTE TABLE, not `app.openapi()` -- found auditing this in
    round 47, the same blindness `test_every_http_route_is_named_in_the_readme`
    below had just had removed. `routers/views.py` is an
    `APIRouter(include_in_schema=False)`, so nothing on the server-rendered
    surface reaches the schema -- and that surface is where an upload FORM
    and its POST handler would naturally land. Measured: adding
    `@router.post("/wiki/{path:path}/attach")` taking `UploadFile = File(...)`
    to views.py left the live, unauthenticated route serving 200 while the
    schema-based version of this guard reported `multipart == []`."""
    import inspect
    from typing import Annotated, get_args, get_origin

    from fastapi import params

    def routes(items, prefix=""):
        for route in items:
            # `app.include_router()` wraps each router in an opaque
            # `_IncludedRouter` that keeps the real one on `original_router`.
            if (original := getattr(route, "original_router", None)) is not None:
                yield from routes(original.routes, prefix)
            elif (nested := getattr(route, "routes", None)) is not None:
                yield from routes(nested, prefix + getattr(route, "path", ""))
            else:
                yield prefix + getattr(route, "path", ""), route

    def upload_params(route) -> list[str]:
        """The two shapes an upload can arrive in: a multipart marker
        (`File()`/`Form()`, in the default or in an `Annotated`) or an
        `UploadFile` annotation."""
        endpoint = getattr(route, "endpoint", None)
        try:
            signature = inspect.signature(endpoint)
        except TypeError:  # not a callable route (a Mount's ASGI app, say)
            return []
        found = []
        for name, parameter in signature.parameters.items():
            annotation = parameter.annotation
            metadata = get_args(annotation)[1:] if get_origin(annotation) is Annotated else ()
            if any(isinstance(marker, params.File | params.Form) for marker in (parameter.default, *metadata)):
                found.append(name)
            elif "UploadFile" in str(annotation):
                found.append(name)
        return found

    table = list(routes(client.app.routes))
    # The walk itself needs a guard: if it stopped descending into the
    # routers, every assertion below would hold for the wrong reason.
    assert {"/pages/{path:path}", "/wiki/{path:path}", "/assets/{path:path}"} <= {path for path, _ in table}

    uploads = [(path, name) for path, route in table for name in upload_params(route)]
    assert uploads == [("/assets", "file")], "exactly one route takes bytes, and it is POST /assets"

    asset_routes = {path: sorted(route.methods) for path, route in table if path.startswith("/assets")}
    # Enumerated, not just "the methods look right": a new route appearing on
    # this surface should have to be looked at even when it is a GET. The two
    # reads take a path and return what is already on disk; the one write is
    # the collection, because where an upload lands is what it decides.
    assert asset_routes == {
        "/assets": ["POST"],
        "/assets/{path:path}": ["GET"],
        "/assets/{path:path}/preview": ["GET"],
    }, "the attachment surface is two reads and one argued-for write"

    # The three bounds, each checked by making the request that should hit it
    # -- a route whose guards were dropped would still satisfy every
    # structural assertion above.
    from tests.test_editor import _settings_patched, _test_settings

    settings = _test_settings(client)
    png = b"\x89PNG\r\n\x1a\n" + b"\0" * 32

    refused_type = client.post("/assets", files={"file": ("payload.zip", b"PK\x03\x04", "application/zip")})
    assert refused_type.status_code == 415, "the extension allowlist is the serving allowlist"

    too_big = b"\0" * (settings.max_upload_bytes + 1)
    refused_size = client.post("/assets", files={"file": ("huge.png", too_big, "image/png")})
    assert refused_size.status_code == 413, "the size cap is enforced"

    accepted = client.post("/assets", files={"file": ("ok.png", png, "image/png")})
    assert accepted.status_code == 201, accepted.text

    # And the deployment switch, which is the bound D11's reasoning survives as.
    with _settings_patched(client, allow_upload=False):
        assert client.post("/assets", files={"file": ("no.png", png, "image/png")}).status_code == 403

    # The schema half of the old guard, kept: a declarative multipart body
    # (`Body(media_type=...)`) carries no file/form parameter to find above.
    schema = client.app.openapi()
    multipart = [
        (path, method)
        for path, methods in schema["paths"].items()
        for method, operation in methods.items()
        if any("multipart" in media for media in (operation.get("requestBody") or {}).get("content", {}))
    ]
    assert multipart == [("/assets", "post")], "the upload is the only multipart request body"


def test_every_markup_call_is_a_declared_trust_boundary() -> None:
    """`Markup(...)` is one of the two ways to put a string into a template
    WITHOUT escaping it, so each call is a place XSS has to be argued away
    rather than prevented. AGENTS.md records the invariant: they all live in
    `templating.py`, and each carries a `# noqa: S704` explaining itself.

    Enforced here rather than counted in prose. That note said "four" and
    there are six -- the count rots every time a static asset is added, while
    the property it was standing in for does not. What matters is that a fifth
    (or seventh) cannot appear somewhere else, or appear unexplained, without
    something noticing.

    The OTHER way is Jinja's `|safe` filter, which this scan cannot see: it
    walks `moziwiki/**/*.py` and a template is not Python. This docstring
    claimed `Markup(...)` was "the one way" until round 47, while
    `view_page.html` had been using `|safe` twice the whole time -- see
    `test_every_safe_filter_in_a_template_is_argued_for` below, which holds
    that half to the same standard."""
    import re

    root = Path(__file__).resolve().parent.parent / "src" / "moziwiki" / "moziwiki"
    call = re.compile(r"\bMarkup\(")

    offenders = []
    for source in sorted(root.rglob("*.py")):
        for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
            if not call.search(line):
                continue
            where = source.relative_to(root)
            if where.parts[0] in ("plugins.py", "plugin"):
                continue  # held to `test_plugins_wrap_only_literals_in_markup`
            if where.as_posix() != "templating.py":
                offenders.append(f"{where}:{number} builds Markup outside the template layer")
            elif "noqa: S704" not in line:
                offenders.append(f"{where}:{number} builds Markup with no S704 justification")

    assert offenders == [], offenders


def test_plugins_wrap_only_literals_in_markup() -> None:
    """A plugin builds HTML, so `Markup` is its tool. Around a literal it is
    safe, and `.format()` escapes what goes in; around a value it is not."""
    import ast

    root = Path(__file__).resolve().parent.parent / "src" / "moziwiki" / "moziwiki"
    calls = [
        (source.name, call)
        for source in (root / "plugins.py", *(root / "plugin").glob("*.py"))
        for call in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "Markup"
    ]
    assert calls
    assert [(name, call.lineno) for name, call in calls if not isinstance(call.args[0], ast.Constant)] == []


def test_every_safe_filter_in_a_template_is_argued_for() -> None:
    """The template-side half of the trust boundary above, added in round 47.

    `{{ value|safe }}` puts a plain `str` into the page unescaped exactly as
    `Markup(...)` does, and unlike `Markup(...)` it needs no marker to exist --
    so the discipline AGENTS.md describes ("each one is XSS argued away rather
    than prevented") applied to the Python half only, while the two live uses
    (`content_html` and `item.text`, both in `view_page.html`) happened to be
    argued in template comments that nothing checked.

    Requires the comment, not a count or an allowlist: a new `|safe` fails
    this until someone writes down, in the template itself, why that value is
    already safe."""
    import re

    templates = Path(__file__).resolve().parent.parent / "src" / "moziwiki" / "moziwiki" / "templates"
    comment = re.compile(r"\{#(.*?)#\}", re.DOTALL)
    safe_filter = re.compile(r"([\w.]*)\s*\|\s*safe\b")

    offenders = []
    checked = []
    for template in sorted(path for path in templates.rglob("*") if path.is_file()):
        text = template.read_text(encoding="utf-8")
        # Comments are where the argument lives, so they are stripped from
        # the code being scanned (a comment saying "hence `|safe`" is not
        # itself a use) and searched separately.
        argued = " ".join(comment.findall(text))
        where = template.relative_to(templates).as_posix()
        for expression in safe_filter.findall(comment.sub("", text)):
            checked.append(f"{where}:{expression}")
            if not expression:
                offenders.append(f"{where} pipes an expression this guard cannot name into |safe")
            elif expression not in argued:
                offenders.append(f"{where} uses `{expression}|safe` with no {{# ... #}} comment naming it")

    assert offenders == [], offenders
    # The scan itself needs a guard: a broken regex or a moved template
    # directory would make `offenders` empty for the wrong reason.
    assert checked == ["action.html:content_html", "view_page.html:content_html", "view_page.html:item.text"], checked


def test_every_http_route_is_named_in_the_readme(client) -> None:
    """The MCP tool list has had this guard since `orphan_assets` shipped
    without being added to it. The HTTP routes had none, and they are
    documented in TWO places -- README.md and AGENTS.md both carry the
    router line -- which is the arrangement this repo keeps paying for.

    It cost something this session: `/ambiguous-targets` and
    `/external-changes` were added to AGENTS.md and missed in README, so the
    surface a person reads about did not mention two endpoints that exist.

    Walks the ROUTE TABLE, not `app.openapi()` -- found auditing this in
    round 47. The schema only carries routes with `include_in_schema=True`,
    and every server-rendered HTML route sets it False, so the nine screens
    a person actually browses were the one part of the surface this guard
    could not see -- and three of them (`/graph-page`,
    `/recent-changes-page`, `/tags/{tag}`) were undocumented the whole time
    it was passing. A guard blind to the half most likely to drift is worse
    than none, because it reads as coverage."""
    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")

    # FastAPI's own machinery, not this app's surface -- nothing for a
    # reader of README to look up.
    builtin = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}

    def paths(routes, prefix=""):
        for route in routes:
            # `app.include_router()` wraps each router in an opaque
            # `_IncludedRouter` that keeps the real one on `original_router`.
            if (original := getattr(route, "original_router", None)) is not None:
                yield from paths(original.routes, prefix)
            elif (nested := getattr(route, "routes", None)) is not None:
                yield from paths(nested, prefix + getattr(route, "path", ""))
            elif path := getattr(route, "path", ""):
                yield prefix + path

    missing = sorted(
        {
            path
            for path in paths(client.app.routes)
            if path not in builtin
            # `/pages/{path}/history` documents as `/pages`; the prefix is
            # what a reader looks for, not the templated tail.
            and (prefix := path.split("{")[0].rstrip("/"))
            and prefix not in readme
        }
    )

    assert missing == [], missing

    # The walk itself needs a guard: if it silently stopped descending into
    # the routers, `missing` would be empty for the wrong reason.
    found = set(paths(client.app.routes))
    assert {"/wiki/{path:path}", "/tags/{tag:path}", "/pages/{path:path}"} <= found, sorted(found)


def test_every_file_under_templates_is_named_in_the_readme() -> None:
    """The same guard as above, one directory over, for the other surface
    README documents TWICE.

    `office.css` shipped in 009e970 with AGENTS.md and docs/SPEC.md updated
    and README's 아키텍처 tree left behind -- the identical miss that lost
    `/ambiguous-targets` above, and worse in one respect: a route can be
    found by browsing the app, while a 58 KB stylesheet inlined into a page
    only when `needs_office` is set can be found by reading that tree or not
    at all.

    The two halves of `moziwiki/templates/` are documented differently, so
    they are asserted differently:

    * the SCREENS are covered by a PROPERTY -- "Jinja2 템플릿 -- 화면당 1개 +
      base.html/_macros.html" -- and a property does not rot when a screen is
      added, so nothing here asks the tree to name them one at a time. A
      screen is a template that extends `base.html`; that is the definition
      that sentence is making, spelled out so the rest of this guard can
      subtract it.
    * everything else has no property to stand on. The inlined ASSETS -- the
      stylesheets and the scripts, which are not templates at all -- must be
      in the TREE, because the tree is where a reader goes looking for a
      file. The non-screen TEMPLATES (a partial, an include, the preview
      fragment) must at least be named somewhere in README; `katex_head.html`
      is named where the CDN exception is argued, which is the right place
      for it, and demanding the tree as well would be asking prose to repeat
      itself.
    """
    root = Path(__file__).resolve().parent.parent
    readme = (root / "README.md").read_text(encoding="utf-8")
    tree = readme.split("## 아키텍처 한눈에", 1)[1].split("```")[1]
    assert "moziwiki/" in tree and "templates/" in tree, tree[:200]

    templates = root / "src" / "moziwiki" / "moziwiki" / "templates"
    files = sorted(path for path in templates.rglob("*") if path.is_file())
    text = {path: path.read_text(encoding="utf-8") for path in files}

    assets = [path for path in files if path.suffix != ".html"]
    screens = [path for path in files if text[path].startswith('{% extends "base.html" %}')]
    partials = [path for path in files if path.suffix == ".html" and path not in screens]

    assert [path.name for path in assets if path.name not in tree] == [], (
        f"inlined but absent from README's 아키텍처 tree: {[path.name for path in assets if path.name not in tree]}"
    )
    assert [path.name for path in partials if path.name not in readme] == [], (
        f"a template that is not a screen and is nowhere in README: "
        f"{[path.name for path in partials if path.name not in readme]}"
    )

    # The walk and the three-way split both need a guard, for the same reason
    # the route walk above does: a moved directory or a changed `extends`
    # spelling would empty every list here and read as coverage.
    # `wiki.css` was in this set until round 56 moved it to
    # `moziwiki/static/wiki.css`. It is NOT re-added by widening this walk to
    # `static/`: the name of this test would then be false, and `static/` has
    # a directory (`vendor/`) that is documented as a directory rather than
    # file by file. `test_every_non_vendor_file_under_static_is_named_in_the_
    # readme` below is the sibling that covers it.
    assert {"office.css", "office_preview.js"} <= {path.name for path in assets}
    assert {"view_page.html", "search.html"} <= {path.name for path in screens}
    assert {"base.html", "_macros.html", "katex_head.html", "office_preview.html"} <= {path.name for path in partials}


def test_every_non_vendor_file_under_static_is_named_in_the_readme() -> None:
    """The sibling of the guard above, for the directory `wiki.css` moved into
    in round 56 -- and the reason that move needed a new guard at all.

    Until then `moziwiki/static/` held nothing but vendored bundles, which
    README documents as a pair of lines under `static/vendor/` and which
    nobody edits: `vendor/` earns its exclusion here twice over, because
    `moziwiki/static/vendor/README.md` is deliberately not in the tree (it
    argues the vendoring, and the tree points a reader at it) and because a
    per-file rule over a vendored bundle directory is a rule about somebody
    else's release process.

    `wiki.css` is different in the way that matters: it is first-party, it is
    edited, and it is now reachable ONLY by a `<link>` -- so a reader looking
    for the global stylesheet in the templates directory, where it lived for
    every round before this one, finds nothing and has no other place to look
    but this tree.
    """
    root = Path(__file__).resolve().parent.parent
    readme = (root / "README.md").read_text(encoding="utf-8")
    tree = readme.split("## 아키텍처 한눈에", 1)[1].split("```")[1]
    assert "moziwiki/" in tree and "static/" in tree, tree[:200]

    static = root / "src" / "moziwiki" / "moziwiki" / "static"
    names = sorted(
        path.name for path in static.rglob("*") if path.is_file() and "vendor" not in path.relative_to(static).parts
    )

    # An ENTRY in the tree, not a substring of it -- the name has to begin a
    # line. A bare `name in tree` looked equivalent and was not: `wiki.css` is
    # also spoken about inside the `office.css` line's own comment, so
    # deleting the `wiki.css` entry outright left this guard green (measured
    # while writing it, in round 56). What a reader scans this tree for is the
    # column of names, and that is what is asserted.
    entries = [line.strip() for line in tree.splitlines() if line.strip()]
    missing = [name for name in names if not any(entry.startswith(name) for entry in entries)]
    assert missing == [], f"served from /static but absent from README's 아키텍처 tree: {missing}"
    # The walk needs its own guard for the same reason the one above does: a
    # moved directory or a broken exclusion would empty `names` and read as
    # coverage. `wiki.css` is the file this guard exists for.
    assert {"wiki.css"} <= set(names), names


def test_the_stylesheet_url_is_a_pure_function_of_the_stylesheet() -> None:
    """`CSS_URL`'s `?v=` is the content hash of the bytes it points at.

    That is the whole cache story for the global stylesheet: the `/static`
    mount sends no `Cache-Control` (deliberately -- a blanket max-age there
    would pin the hard-coded `/static/vendor/*.js` URLs into every warm
    cache), so this query string is what closes RFC 9111's heuristic
    freshness window after a deploy.

    Recomputed here rather than compared against a literal: a hash written
    into a test is a hash somebody updates to make the test pass, which is
    the failure this guard is supposed to catch. What it actually pins is
    that the fingerprint is a function of the CONTENT -- not a version
    string somebody has to remember to bump, and not the file's mtime, which
    changes on a `git clone` that changed nothing.
    """
    import hashlib

    from moziwiki import templating

    digest = hashlib.sha256(templating._CSS.encode("utf-8")).hexdigest()
    assert templating.CSS_URL == f"/static/wiki.css?v={digest[:12]}", templating.CSS_URL
    # And the path half really is under the mounted directory, by the same
    # constant the mount uses -- not a second spelling that could drift.
    assert (templating.STATIC_DIR / "wiki.css").is_file()
    assert templating.STATIC_DIR.name == "static"


def test_the_image_pins_one_worker_rather_than_inheriting_web_concurrency() -> None:
    """ "ONE worker, deliberately" is an invariant `LocalFileStorage`'s
    per-page lock table depends on -- the table lives on the instance,
    memoized per process, so a second worker over one WIKI_ROOT leaves
    concurrent writes to the same page racing with no lock between them.

    uvicorn reads `$WEB_CONCURRENCY` whenever `--workers` is absent
    (`uvicorn/config.py`: `if workers is None and "WEB_CONCURRENCY" in
    os.environ`), so leaving it to the default made the invariant a
    property of `compose.yaml` -- which pins `WEB_CONCURRENCY: 1` -- rather
    than of the IMAGE. A plain `docker run -e WEB_CONCURRENCY=4`, a
    Kubernetes manifest, or a platform that injects that variable by
    convention got four processes and no lock (found auditing this in
    round 47).
    """
    root = Path(__file__).resolve().parent.parent
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")

    cmd = [line for line in dockerfile.splitlines() if line.startswith("CMD ")]
    assert len(cmd) == 1, cmd
    assert '"--workers", "1"' in cmd[0], cmd[0]

    # compose.yaml's belt-and-braces pin stays, and stays at 1.
    compose = (root / "compose.yaml").read_text(encoding="utf-8")
    assert "WEB_CONCURRENCY: 1" in compose


def test_no_malformed_conditional_request_header_can_500_a_route_that_reads_one(client, tmp_path: Path) -> None:
    """Regression test for a confirmed HIGH round-50 audit finding: the
    asset route's `_if_modified_since_matches()` caught `(TypeError,
    ValueError)` around `email.utils.parsedate_to_datetime()`, but on
    CPython 3.13.0-3.13.14 that function builds its `datetime` with no
    guard of its own, so a year or a timezone offset too large for the C
    int escapes as a bare `OverflowError`. `If-Modified-Since: Thu, 01 Jan
    999999999999 00:00:00 GMT` on any existing attachment therefore
    answered 500 (measured on this repo's venv, 3.13.5, on GET and on HEAD
    alike); 3.13.15+ re-raises the same overflow as `ValueError` and
    answered 200, so the function's docstring promise -- a header that
    fails to parse "falls through to an ordinary 200" and "costs nothing"
    -- was a property of whichever stdlib happened to be installed rather
    than of the code. `pyproject.toml` allows more than one.

    Written as the general invariant rather than as the single header
    value, because the class is "a client-supplied conditional-request
    header is parsed, and the parser has failure modes the caller did not
    enumerate": every route that reads one is swept, with values that are
    hostile in different ways (unparseable, arithmetic overflow in the
    year, overflow in the tz offset, empty, non-ASCII-adjacent junk).
    Nothing here may be a 5xx -- these are all client input.

    Fails rather than hangs without the fix: the two overflow rows return
    500 immediately (and, under `TestClient`'s default
    `raise_server_exceptions=True`, surface as the raw `OverflowError`)."""
    root = tmp_path / "wiki"
    (root / "attachments").mkdir(parents=True, exist_ok=True)
    (root / "attachments" / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (root / "P.md").write_text("body\n", encoding="utf-8")

    hostile_dates = [
        "Thu, 01 Jan 999999999999 00:00:00 GMT",  # year overflows the C int
        "Thu, 01 Jan 2020 00:00:00 +99999999999999999999",  # tz offset does
        "Mon, 32 Foo 20x0 99:99:99 XYZ",
        "not-a-date",
        "",
        "0",
    ]
    hostile_tags = ['"', "W/", ",,,", "", '"a", *, "b"']

    failures = []
    for value in hostile_dates:
        for method in ("GET", "HEAD"):
            response = client.request(method, "/assets/attachments/a.png", headers={"If-Modified-Since": value})
            if response.status_code >= 500:
                failures.append((method, "If-Modified-Since", value, response.status_code))
    for value in hostile_tags:
        for method in ("GET", "HEAD"):
            response = client.request(method, "/assets/attachments/a.png", headers={"If-None-Match": value})
            if response.status_code >= 500:
                failures.append((method, "If-None-Match", value, response.status_code))
        for header in ("If-Match", "If-None-Match"):
            response = client.put(
                "/pages/P.md",
                json={"content": "x", "author": "a"},
                headers={header: value},
            )
            if response.status_code >= 500:
                failures.append(("PUT", header, value, response.status_code))
        response = client.delete("/pages/P.md", headers={"If-Match": value})
        if response.status_code >= 500:
            failures.append(("DELETE", "If-Match", value, response.status_code))

    assert not failures, failures


def test_every_status_these_routes_really_answer_is_in_the_generated_spec(client, tmp_path: Path) -> None:
    """Regression test for a confirmed round-50 audit finding: ten
    route/method pairs answered a status the published OpenAPI did not
    declare -- `GET /assets/{path}` alone was short 206, 400, 404 and 416,
    on the very route whose own `304` comment tells the next reader that
    keeping the spec accurate "for every genuinely reachable status code"
    is this codebase's practice. Its `/preview` sibling, sixty lines above,
    already declared its 404, and `routers/pages.py`'s
    `_clarify_error_for_malformed_version` docstring asserts a 404 the
    spec said `GET /pages/{path}/versions/{version}` could not produce.

    A generated client (openapi-generator, orval -- the consumers
    `routers/pages.py`'s comments reason about) builds its typed union
    from `responses` alone, so an undeclared status is not a branch it
    lacks, it is a protocol violation it raises on.

    The check is the audit's own method, not a restatement of the
    decorators: every row below is DRIVEN against the running app and the
    status it actually returns is looked up in the live
    `/openapi.json`. A row whose real status changes therefore has to be
    re-declared or the test goes red -- it cannot pass by being edited to
    agree with the code."""
    root = tmp_path / "wiki"
    (root / "attachments").mkdir(parents=True, exist_ok=True)
    (root / "attachments" / "a.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 100)

    client.put("/pages/P.md", json={"content": "hi", "author": "a"}, headers={"If-None-Match": "*"})
    client.put("/pages/P.md", json={"content": "hi2", "author": "a"}, headers={"If-Match": '"1.0"'})
    etag = client.get("/assets/attachments/a.png").headers["etag"]

    bad = "..%2Fx.md"
    probes = [
        # (spec path template, method, request kwargs)
        ("/assets/{path}", "get", {"url": "/assets/attachments/a.png"}),
        ("/assets/{path}", "get", {"url": "/assets/attachments/a.png", "headers": {"If-None-Match": etag}}),
        ("/assets/{path}", "get", {"url": "/assets/attachments/a.png", "headers": {"Range": "bytes=0-9"}}),
        ("/assets/{path}", "get", {"url": "/assets/attachments/a.png", "headers": {"Range": "bytes=500-600"}}),
        ("/assets/{path}", "get", {"url": "/assets/attachments/a.png", "headers": {"Range": "bytes=zzz"}}),
        ("/assets/{path}", "get", {"url": "/assets/attachments/nope.png"}),
        ("/assets/{path}", "get", {"url": "/assets/../etc/passwd"}),
        ("/assets/{path}/preview", "get", {"url": "/assets/attachments/nope.docx/preview"}),
        ("/assets/{path}/preview", "get", {"url": f"/assets/{bad}/preview"}),
        ("/pages/{path}", "get", {"url": "/pages/P.md"}),
        ("/pages/{path}", "get", {"url": "/pages/Nope.md"}),
        ("/pages/{path}", "get", {"url": f"/pages/{bad}"}),
        ("/pages/{path}/history", "get", {"url": "/pages/P.md/history"}),
        ("/pages/{path}/history", "get", {"url": "/pages/Nope.md/history"}),
        ("/pages/{path}/history", "get", {"url": f"/pages/{bad}/history"}),
        ("/pages/{path}/versions/{version}", "get", {"url": "/pages/P.md/versions/1.0"}),
        ("/pages/{path}/versions/{version}", "get", {"url": "/pages/P.md/versions/9.9"}),
        ("/pages/{path}/versions/{version}", "get", {"url": "/pages/Nope.md/versions/1.0"}),
        ("/pages/{path}/versions/{version}", "get", {"url": f"/pages/{bad}/versions/1.0"}),
        ("/pages/{path}/diff", "get", {"url": "/pages/P.md/diff?a=1.0&b=1.1"}),
        ("/pages/{path}/diff", "get", {"url": "/pages/P.md/diff?a=9.9&b=1.1"}),
        ("/pages/{path}/diff", "get", {"url": "/pages/Nope.md/diff?a=1.0&b=1.1"}),
        ("/pages/{path}/diff", "get", {"url": f"/pages/{bad}/diff?a=1.0&b=1.1"}),
        ("/pages/{path}/backlinks", "get", {"url": "/pages/P.md/backlinks"}),
        ("/pages/{path}/backlinks", "get", {"url": f"/pages/{bad}/backlinks"}),
        ("/pages", "get", {"url": "/pages"}),
        (
            "/pages/{path}",
            "put",
            {"url": f"/pages/{bad}", "json": {"content": "x", "author": "a"}, "headers": {"If-None-Match": "*"}},
        ),
        (
            "/pages/{path}",
            "put",
            {"url": "/pages/New.md", "json": {"content": "x", "author": "a"}, "headers": {"If-None-Match": "*"}},
        ),
        (
            "/pages/{path}",
            "put",
            {"url": "/pages/P.md", "json": {"content": "x", "author": "a"}, "headers": {"If-Match": '"1.1"'}},
        ),
        ("/pages/{path}/move", "post", {"url": "/pages/P.md/move", "json": {"to": "../x.md", "author": "a"}}),
        ("/pages/{path}/move", "post", {"url": f"/pages/{bad}/move", "json": {"to": "Q.md", "author": "a"}}),
        ("/pages/{path}/move", "post", {"url": "/pages/Nope.md/move", "json": {"to": "Q.md", "author": "a"}}),
        ("/pages/{path}", "delete", {"url": f"/pages/{bad}", "headers": {"If-Match": '"1.0"'}}),
        ("/pages/{path}", "delete", {"url": "/pages/New.md", "headers": {"If-Match": '"1.0"'}}),
    ]

    spec = client.get("/openapi.json").json()
    undocumented = []
    for template, method, kwargs in probes:
        response = client.request(method.upper(), **kwargs)
        assert response.status_code < 500, (template, method, kwargs, response.status_code)
        declared = {int(code) for code in spec["paths"][template][method]["responses"]}
        if response.status_code not in declared:
            undocumented.append((method.upper(), kwargs["url"], response.status_code, sorted(declared)))

    assert not undocumented, undocumented


def test_the_html_search_pages_cut_banner_is_tied_to_the_limit_it_reports_on(client, tmp_path: Path) -> None:
    """Regression test for a confirmed round-50 audit finding: the search
    screen (now the plugin FullSearch) wrote the number 100 twice, forty lines apart -- `storage.search(q,
    limit=100)` and `truncated=len(hits) >= 100`. Changing only the second
    to 10000 left the whole suite green, after which a query that really
    did stop at the limit rendered with `truncated` false and
    `search.html`'s "(stopped at the limit -- there may be more)" state
    never appeared; changing only the first fires the banner when nothing
    was cut. `routers/wiki.py`, the JSON half, already had the correct
    shape (`limit=limit` / `len(hits) >= limit`), so this was the one copy
    that duplicated the literal instead of reusing the value.

    Both sides of the ceiling are driven, and the ceiling is pinned as an
    ABSOLUTE number rather than one derived from the constant it pins --
    the vault below is built from the literal 100, so moving
    `_MOST` without meaning to fails here instead of passing
    by arithmetic."""
    from moziwiki.plugins import load

    assert load()["fullsearch"]._MOST == 100

    root = tmp_path / "wiki"
    root.mkdir(parents=True, exist_ok=True)
    banner = "(stopped at the limit"

    # 99 matches: under the ceiling, nothing was cut, no banner.
    for i in range(99):
        (root / f"N{i:03d}.md").write_text("needle\n", encoding="utf-8")
    under = client.get("/wiki", params={"action": "fullsearch", "value": "needle"})
    assert under.status_code == 200
    assert banner not in under.text
    assert "99 pages matching" in under.text

    # 101 matches: the scan stops at 100, so the reader must be told.
    for i in range(99, 101):
        (root / f"N{i:03d}.md").write_text("needle\n", encoding="utf-8")
    over = client.get("/wiki", params={"action": "fullsearch", "value": "needle"})
    assert over.status_code == 200
    assert banner in over.text
    assert "100 pages matching" in over.text


# -- round 52 ---------------------------------------------------------------


def test_the_health_probes_that_can_freeze_the_worker_number_exactly_forty() -> None:
    """Regression test for a confirmed round-52 audit finding, pinning the
    absolute number `/health`'s own docstring now states.

    Round 49 made `/health` a plain `def` so its blocking
    `read_snapshot_status()` would leave the event loop, and measured a
    single stalled probe no longer delaying anything. The docstring wrote
    that up as "it never waits on the probe at all", unqualified. A sync
    route does not stop blocking -- it moves the block onto a threadpool
    token, and anyio's default thread limiter holds a FIXED number of them
    per event loop, shared by every sync route in this app and by
    `mcp_server._run`. So the fix moved a whole-worker stall threshold from
    1 concurrent probe to exactly that number; it did not remove it. Round
    52 re-measured against the real app with a 2.0 s stall: N=1 -> 0.255 s,
    N=20 -> 0.254 s, N=39 -> 0.254 s, N=40 -> 2.028 s, N=60 -> 2.040 s. A
    sharp step, and `/health` is the one route here called unattended on a
    timer, so `stall_duration / probe_interval` reaches it on its own.

    Pinned as the ABSOLUTE value rather than by re-deriving it from anyio,
    because the docstring's arithmetic (a 200 s stall against a 5 s liveness
    interval is 40 probes) is written in terms of this number. A test that
    read the limiter and compared it to itself would pass on any value and
    leave the prose to rot.

    The step itself is not driven here: it needs 40 concurrent 2-second
    requests, which is 2 seconds of wall clock in a suite that has 40 timing
    tests already."""
    import anyio

    async def limiter_tokens() -> float:
        return anyio.to_thread.current_default_thread_limiter().total_tokens

    assert anyio.run(limiter_tokens) == 40

    from moziwiki import main

    doc = main.health.__doc__
    assert "N=40" in doc, "the measured step has to stay in the docstring the number belongs to"
    assert "40 tokens per event loop" in doc


def test_a_legacy_or_offset_if_modified_since_is_answered_correctly(client, tmp_path: Path) -> None:
    """Regression test for a confirmed round-52 audit finding: the naive-
    timezone branch of `_if_modified_since_matches()` had no test at all.
    Mutating its `if since.tzinfo is None` to `is not None` survived the
    whole suite, and it is not an equivalent change -- it breaks in two
    directions at once.

    Measured through `email.utils.parsedate_to_datetime`, which is what that
    function parses with: `'Sun Nov  6 08:49:37 1994'` (the asctime form RFC
    7231 §7.1.1.1 requires servers to accept) comes back with `tzinfo=None`;
    `'... GMT'` comes back UTC; `'... +0900'` comes back UTC+09:00. Only the
    middle one was exercised anywhere, and for a GMT date the branch is a
    no-op either way, which is exactly why the mutant lived.

    Inverted, a naive value stays naive and the comparison one line down
    raises `TypeError: can't compare offset-naive and offset-aware
    datetimes`, so every asset URL 500s for a client sending the legacy
    format; and an offset-carrying value has its tzinfo REPLACED rather than
    converted, moving the instant by the offset. Both rows below fail rather
    than hang: they assert on a completed response.

    Driven through the real route, with the asset's mtime pinned, so the
    answers are the 304/200 a cache actually receives."""
    import os

    root = tmp_path / "wiki"
    (root / "attachments").mkdir(parents=True, exist_ok=True)
    asset = root / "attachments" / "a.png"
    asset.write_bytes(b"\x89PNG\r\n\x1a\n")

    # 1994-11-06 08:49:37 UTC -- the instant the asctime example names.
    mtime = 784111777
    os.utime(asset, (mtime, mtime))

    def get(value: str) -> int:
        return client.get("/assets/attachments/a.png", headers={"If-Modified-Since": value}).status_code

    # Naive (asctime): same second as the file's mtime, so NOT modified.
    assert get("Sun Nov  6 08:49:37 1994") == 304
    # One second earlier: modified since, so the body is served.
    assert get("Sun Nov  6 08:49:36 1994") == 200
    # Never a 5xx, which is the shape the inverted branch produces.
    assert get("Sun Nov  6 08:49:37 1994") < 500

    # Aware, with a real offset: 09:49:37 +0100 IS 08:49:37 UTC, so this is
    # the same instant and must answer 304. Replacing the tzinfo instead of
    # honouring it would read it as 09:49:37 UTC -- an hour later, still 304
    # -- so the discriminating row is the one an hour the other way.
    assert get("Sun, 06 Nov 1994 09:49:37 +0100") == 304
    assert get("Sun, 06 Nov 1994 08:49:37 +0100") == 200, "an offset date must be converted, not relabelled"


def test_reconcile_counts_a_page_that_vanished_mid_sweep_as_scanned_and_in_sync(client, monkeypatch) -> None:
    """Regression test for a confirmed round-52 audit finding, pinning the
    contract `ReconcileRead` now publishes rather than the one it used to.

    `scanned` was documented as "Pages examined." and `in_sync` as "`scanned`
    minus everything above -- pages whose live file already matched history".
    Neither describes a page DELETED or MOVED between the sweep's opening
    `list_page_paths()` and the sweep reaching it: `_reconcile_one()` returns
    `None` for it -- the same answer it gives for a page that is genuinely in
    sync -- so it lands in none of captured/skipped/failed and the
    subtraction counts it as verified. It was neither examined nor found to
    match history.

    Storage cannot currently tell those two `None`s apart, so the honest fix
    is the published description: both fields now say what they are, and
    `in_sync` is documented as an UPPER BOUND. This drives the shape
    deterministically -- one page unlinked while the sweep is on the first --
    so the documented caveat is enforced rather than asserted in prose, and
    so a later change that makes the count exact fails here and has to update
    the description with it.

    Fails rather than hangs: `reconcile()` is a bounded sweep over three
    pages."""
    from moziwiki.storage import local as local_storage

    for name in ("a.md", "b.md", "z.md"):
        client.put(f"/pages/{name}", json={"content": "body\n"}, headers={"If-None-Match": "*"})

    real = local_storage.LocalFileStorage._reconcile_one

    def unlink_z_first(self, path: str):
        if path == "a.md":
            (self.root / "z.md").unlink(missing_ok=True)
        return real(self, path)

    monkeypatch.setattr(local_storage.LocalFileStorage, "_reconcile_one", unlink_z_first)

    report = client.post("/reconcile").json()

    assert report["scanned"] == 3
    assert report["captured"] == [] and report["skipped"] == [] and report["failed"] == []
    assert report["in_sync"] == 3, "the vanished page is counted as verified, which is why it is an UPPER BOUND"
    assert len(client.get("/pages").json()) == 2, "and only two pages are actually there"

    schema = client.app.openapi()["components"]["schemas"]["ReconcileRead"]["properties"]
    assert "upper" in schema["in_sync"]["description"].lower(), "the caveat has to reach a client reading the spec"
    assert "DELETED or MOVED" in schema["scanned"]["description"]


# The residual-5 shape from SPEC 4.5, driven in a child process: create a
# page, let an external writer replace the live file behind the app's back,
# then make the app destroy it.
_CAPTURE_IN_A_DEPLOYED_PROCESS = """
import logging.config
import sys

import uvicorn.config

# Exactly what `uvicorn moziwiki.main:app` does, in the order it does it:
# configure logging from LOGGING_CONFIG, and only then import the app.
logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)

from fastapi.testclient import TestClient
from moziwiki.main import app

root = sys.argv[1]
with TestClient(app) as client:
    created = client.put("/pages/Note.md", json={"content": "one\\n", "author": "t"})
    assert created.status_code == 201, created.status_code
    with open(root + "/Note.md", "w", encoding="utf-8") as fh:
        fh.write("imported record 1\\nimported record 2\\n")
    destroyed = client.put(
        "/pages/Note.md",
        json={"content": "two\\n", "author": "t"},
        headers={"If-Match": created.headers["ETag"]},
    )
    assert destroyed.status_code == 200, destroyed.status_code
"""


@pytest.mark.parametrize("mcp", [False, True], ids=["mcp-off", "mcp-on"])
def test_a_capture_log_record_reaches_a_handler_in_the_deployed_process(tmp_path: Path, mcp: bool) -> None:
    """Regression test for a confirmed round-56 audit finding: nothing in this
    app configured logging, so the one mitigation SPEC 4.5's fifth residual
    has -- the INFO line a successful capture leaves -- did not exist in the
    deployed process.

    Under `uvicorn moziwiki.main:app`, uvicorn's default `LOGGING_CONFIG`
    declares `uvicorn`, `uvicorn.error` and `uvicorn.access` and nothing else,
    leaving the root logger with no handlers at level WARNING. Measured on the
    tree before the fix, running exactly this scenario: the capture line
    reached stderr 0 times with MCP off, and 1 time with MCP on -- because
    `mount_mcp()` imports `moziwiki.mcp_server`, whose module-scope
    `MCPServer(...)` calls the MCP SDK's `configure_logging()`, which calls
    `basicConfig` as a side effect. So the audit trail for a class of silent
    data loss was switched on by whether `WIKI_MCP_TOKEN` happened to be set,
    which is why both halves of the parametrization are here rather than just
    the interesting one.

    Deliberately NOT `caplog`. `caplog` attaches its own handler to the root
    logger, so it proves a record was EMITTED, not that anything in a deployed
    process would ever see it -- which is how this defect survived under ~97
    log assertions in this suite that all stayed green either way. The only
    thing that can distinguish the two is a real subprocess running under the
    real `LOGGING_CONFIG`.

    Asserts the logger NAME appears, not merely that some line did. That is
    the load-bearing half: `main.py` imports the routers, and through them
    `storage.local` and `simple_rcs`, well above its `_configure_logging()`
    call, and `basicConfig` no-ops once the root logger has handlers. If a
    future import-time `basicConfig` anywhere up there wins the race, the
    records still appear -- under somebody else's format, without the name --
    and `WIKI_LOG_LEVEL` is quietly a dead setting. Matching on the name and
    the level catches that; matching on "did anything print" would not."""
    root = tmp_path / "wiki"
    root.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("WIKI_")}
    env["WIKI_ENV_FILE"] = ""  # never read a developer's real .env
    env["WIKI_ROOT"] = str(root)
    if mcp:
        env["WIKI_MCP_TOKEN"] = "token-for-this-test-only"

    result = subprocess.run(  # noqa: S603 -- a constant program and pytest's own tmp_path, no untrusted input
        [sys.executable, "-c", _CAPTURE_IN_A_DEPLOYED_PROCESS, str(root)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    capture_lines = [ln for ln in output.splitlines() if "moziwiki.storage.local" in ln and "INFO" in ln]
    assert capture_lines, f"no capture record reached a handler; the process emitted:\n{output}"
    assert any("(external edit)" in ln for ln in capture_lines), (
        f"a moziwiki.storage.local record got out, but not the capture one:\n{output}"
    )
