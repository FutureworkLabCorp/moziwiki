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


def test_no_endpoint_accepts_an_upload(client) -> None:
    """SPEC section 4.10 D11, which had nothing enforcing it.

    "v1 has no upload" is a decision, and its stated point is not tidiness:
    this HTTP surface has no authentication at all, so an upload route on it
    is an unauthenticated byte sink. The decision also says where an upload
    WOULD go first if it were added -- an MCP tool, which inherits
    `main.mount_mcp`'s token gate for free.

    Pinned the way this repo pins other structural absences (see
    `test_tool_surface_exposes_no_unconditional_write`): a decision nothing
    asserts is a decision the next person re-litigates by accident."""
    schema = client.app.openapi()

    multipart = [
        (path, method)
        for path, methods in schema["paths"].items()
        for method, operation in methods.items()
        if any("multipart" in media for media in (operation.get("requestBody") or {}).get("content", {}))
    ]
    assert multipart == [], "an upload route would arrive as a multipart request body"

    asset_routes = {path: sorted(methods) for path, methods in schema["paths"].items() if path.startswith("/assets")}
    assert asset_routes == {"/assets/{path}": ["get"]}, "the attachment surface stays read-only"


def test_every_markup_call_is_a_declared_trust_boundary() -> None:
    """`Markup(...)` is the one way to put a string into a template WITHOUT
    escaping it, so each call is a place XSS has to be argued away rather than
    prevented. AGENTS.md records the invariant: they all live in
    `templating.py`, and each carries a `# noqa: S704` explaining itself.

    Enforced here rather than counted in prose. That note said "four" and
    there are six -- the count rots every time a static asset is added, while
    the property it was standing in for does not. What matters is that a fifth
    (or seventh) cannot appear somewhere else, or appear unexplained, without
    something noticing."""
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
