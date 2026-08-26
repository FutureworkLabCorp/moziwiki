"""Process-startup-level tests for wiki_api.main -- things that can only be
observed by actually importing the module fresh in a new process, not by
calling into an already-imported wiki_api.main from within this test
suite's own process (Python only ever runs a module's top-level code once
per process, and that already happened importing wiki_api.main.app for
every other test file here)."""

import os
import subprocess
import sys
from pathlib import Path


def test_bad_env_var_fails_fast_at_import_not_lazily_on_first_request() -> None:
    """Regression test for a confirmed round-6 audit finding: `Settings`
    (and its `history_dirname`/`root` validators) used to only ever be
    constructed lazily, on whichever request first happened to hit a route
    that depends on it via FastAPI's `Depends` chain -- `wiki_api.main`
    never called `get_settings()` itself. So a bad `WIKI_*` env var didn't
    fail at process start: `/health` reported 200 the whole time, and only
    the first *real* request 500'd, with no indication anywhere of the
    actual misconfigured env var short of reading a traceback. `main.py`
    now calls `get_settings()` at import time specifically so this fails
    immediately and loudly instead."""
    env = {**os.environ, "WIKI_HISTORY_DIRNAME": "not-hidden"}
    result = subprocess.run(
        [sys.executable, "-c", "import wiki_api.main"],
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
        [sys.executable, "-c", "import wiki_api.main"],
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
        [sys.executable, "-c", "import wiki_api.main"],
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
        [sys.executable, "-c", "import wiki_api.main"],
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
        [sys.executable, "-c", "import wiki_api.main"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_static_directory_has_no_untracked_files() -> None:
    """Regression test for a confirmed round-12 audit finding:
    `wiki_api/static/` (including the vendored `cytoscape.min.js` the graph
    view's `<script>` tag hard-codes a path to) was entirely untracked by
    git (`git status` showed it as `??`), while `main.py`'s
    `app.mount("/static", StaticFiles(...))` -- a hard, import-time
    dependency on that directory existing (`StaticFiles` defaults
    `check_dir=True`, which raises a bare `RuntimeError` at import time,
    before uvicorn even starts serving, if the directory is missing) -- was
    itself only a pending working-tree change. Individually harmless
    (neither was in any commit yet), but combining and pushing them without
    separately remembering `git add wiki_api/static/` (invisible to
    `git add -u`/`git commit -a` precisely because it's untracked) would
    break every fresh clone/CI checkout of this branch at process startup.

    Doesn't actually `git clone` the repo the way this file's other
    process-startup tests do (a clone only ever sees committed history, and
    at the time this bug was found HEAD didn't have the `/static` mount
    line yet either -- cloning HEAD wouldn't reproduce a bug that's about
    what happens once the *pending* changes are committed together).
    Instead asserts the actual condition that would let this regress again:
    no untracked files left anywhere under `wiki_api/static/`."""
    repo_root = Path(__file__).resolve().parent.parent
    result = subprocess.run(
        ["git", "status", "--porcelain", "wiki_api/static"],  # noqa: S607 -- "git" via $PATH is intentional here
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    untracked = [line for line in result.stdout.splitlines() if line.startswith("??")]
    assert not untracked, f"untracked files under wiki_api/static/ (git add them): {untracked}"


def test_tests_directory_has_no_untracked_files() -> None:
    """Regression test for a confirmed round-13 audit finding: this very
    file (`tests/test_main.py`) and `tests/test_errors.py` were themselves
    untracked by git (`git log --all -- tests/test_main.py
    tests/test_errors.py` returned nothing -- never part of any commit, on
    any branch), despite encoding regression-test coverage for three
    previously-confirmed audit findings: the round-6 empty-`WIKI_ROOT`
    fail-fast test above, the round-9 `ResponseValidationError` handler
    test in `test_errors.py`, and the round-12 `wiki_api/static/`
    git-tracking test above. The exact same class of gap round 12 fixed
    for a runtime asset (`wiki_api/static/`) -- except here it's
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

    from wiki_api.config import get_settings
    from wiki_api.dependencies import _local_storage
    from wiki_api.main import mcp_session_manager, mount_mcp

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


def test_no_endpoint_accepts_an_upload(client) -> None:
    """SPEC section 4.10 D11, which had nothing enforcing it.

    "v1 has no upload" is a decision, and its stated point is not tidiness:
    this HTTP surface has no authentication at all, so an upload route on it
    is an unauthenticated byte sink. The decision also says where an upload
    WOULD go first if it were added -- an MCP tool, which inherits
    `main.mount_mcp`'s token gate for free.

    Pinned the way this repo pins other structural absences (see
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
    assert uploads == [], "an upload route takes a file/form parameter"

    asset_routes = {path: sorted(route.methods) for path, route in table if path.startswith("/assets")}
    # Enumerated, not just "every method is GET": the point of D11 is that
    # nothing on this surface accepts bytes, and a new route appearing here
    # should have to be looked at even when it is a GET. `/preview` was added
    # on 2026-08-26 and is read-only in the strongest sense -- it takes a path
    # and returns HTML, and the file it reads is one that was already on disk.
    assert asset_routes == {
        "/assets/{path:path}": ["GET"],
        "/assets/{path:path}/preview": ["GET"],
    }, "the attachment surface stays read-only"

    # The schema half of the old guard, kept: a declarative multipart body
    # (`Body(media_type=...)`) carries no file/form parameter to find above.
    schema = client.app.openapi()
    multipart = [
        (path, method)
        for path, methods in schema["paths"].items()
        for method, operation in methods.items()
        if any("multipart" in media for media in (operation.get("requestBody") or {}).get("content", {}))
    ]
    assert multipart == [], "an upload route would arrive as a multipart request body"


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
    walks `wiki_api/**/*.py` and a template is not Python. This docstring
    claimed `Markup(...)` was "the one way" until round 47, while
    `view_page.html` had been using `|safe` twice the whole time -- see
    `test_every_safe_filter_in_a_template_is_argued_for` below, which holds
    that half to the same standard."""
    import re

    root = Path(__file__).resolve().parent.parent / "wiki_api"
    call = re.compile(r"\bMarkup\(")

    offenders = []
    for source in sorted(root.rglob("*.py")):
        for number, line in enumerate(source.read_text(encoding="utf-8").splitlines(), start=1):
            if not call.search(line):
                continue
            where = source.relative_to(root)
            if where.as_posix() != "templating.py":
                offenders.append(f"{where}:{number} builds Markup outside the template layer")
            elif "noqa: S704" not in line:
                offenders.append(f"{where}:{number} builds Markup with no S704 justification")

    assert offenders == [], offenders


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

    templates = Path(__file__).resolve().parent.parent / "wiki_api" / "templates"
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
    assert checked == ["view_page.html:content_html", "view_page.html:item.text"], checked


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
