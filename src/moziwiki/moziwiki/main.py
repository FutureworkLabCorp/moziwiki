"""FastAPI application entrypoint for the wiki backend (GPC-188).

Run locally:
    uv run python -m uvicorn moziwiki.main:app --reload

Point it at a specific storage root (defaults to ./wiki_data):
    WIKI_ROOT=/path/to/wiki/data uv run python -m uvicorn moziwiki.main:app --reload
"""

import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, FastAPI
from starlette.concurrency import run_in_threadpool
from starlette.staticfiles import StaticFiles

from moziwiki import __version__, templating
from moziwiki.config import Settings, get_settings
from moziwiki.dependencies import _local_storage, get_storage
from moziwiki.errors import register_exception_handlers
from moziwiki.plugins import load
from moziwiki.routers.assets import router as assets_router
from moziwiki.routers.pages import router as pages_router
from moziwiki.routers.views import router as views_router
from moziwiki.routers.wiki import router as wiki_router
from moziwiki.routing import CrossSiteWriteGuard, HeadAsGetMiddleware
from moziwiki.snapshot_status import read_snapshot_status
from moziwiki.storage.local import LocalFileStorage

logger = logging.getLogger(__name__)


@contextlib.asynccontextmanager
async def mcp_session_manager() -> AsyncIterator[None]:
    """Runs the MCP session manager for as long as the host app lives.

    Required, not optional, whenever the MCP app is mounted. A mounted
    sub-application's own lifespan NEVER executes -- `streamable_http_app()`
    wires `session_manager.run()` into the lifespan of the Starlette app it
    returns, and that becomes dead code the moment it's mounted inside
    another app. Without this the mount looks completely fine at startup
    and every MCP request fails.

    Public (no leading underscore) and separate from `mount_mcp` below so
    `tests/test_mcp_server.py` can build a real, MCP-enabled app out of the
    same two pieces this module uses, rather than a hand-copied imitation
    of them that would keep passing after this file drifted.
    """
    from moziwiki.mcp_server import mcp

    async with mcp.session_manager.run():
        yield


def mount_mcp(app: FastAPI, token: str, allowed_hosts: str = "") -> None:
    """Mounts the token-gated MCP app at `/mcp`.

    Split out for the same reason `mcp_session_manager` above is: it is the
    real wiring, callable from a test. Both halves are needed together --
    mounting without running the session manager yields an app that starts
    cleanly and fails every request.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    from moziwiki.mcp_server import BearerTokenMiddleware, mcp

    # ALWAYS passed explicitly, never left to the SDK's default -- see
    # Settings.mcp_allowed_hosts. Omitting it makes `streamable_http_app()`
    # auto-enable DNS-rebinding protection scoped to localhost, which
    # answers 421 to every request on any deployment reached by hostname.
    hosts = [h.strip() for h in allowed_hosts.split(",") if h.strip()]
    # `allowed_origins` DERIVED from the hosts, never the host list itself
    # -- found auditing this in round 47. The same protection covers two
    # different headers with two different grammars: a `Host` is
    # `host[:port]`, an RFC 6454 `Origin` is `scheme://host[:port]`, and
    # the SDK matches each by exact string (or a `:*` port-wildcard
    # prefix, which the scheme prefix leaves intact -- `wiki:*` becomes
    # `http://wiki:*` and still matches `http://wiki:8000`). Passing bare
    # hosts as origins therefore armed a check that could only ever
    # reject: with WIKI_MCP_ALLOWED_HOSTS set as documented, any MCP
    # client that sends an `Origin` at all -- a browser-hosted one always
    # does on a POST -- got 403, and no value of the setting could allow
    # it. Dropping the
    # argument is not the fix either: `_validate_origin` waves through a
    # MISSING Origin and then matches a present one against the list, so
    # an empty list rejects exactly the same requests.
    origins = [f"{scheme}://{host}" for host in hosts for scheme in ("http", "https")]
    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=bool(hosts),
        allowed_hosts=hosts,
        allowed_origins=origins,
    )
    # `streamable_http_path="/"` because the mount point already supplies
    # the `/mcp` prefix -- leaving the default would put the endpoint at
    # `/mcp/mcp`.
    inner = mcp.streamable_http_app(streamable_http_path="/", transport_security=transport_security)
    app.mount("/mcp", BearerTokenMiddleware(inner, token))


def _configure_logging(level: str) -> None:
    """Gives the root logger a handler, so this app's own log lines exist.

    Nothing else in this deployment does. uvicorn's default `LOGGING_CONFIG`
    declares `uvicorn`, `uvicorn.error` and `uvicorn.access` and NOTHING else,
    so under `uvicorn moziwiki.main:app` the root logger is left with zero
    handlers at level WARNING -- every `logger.info(...)` in `moziwiki` went
    nowhere and every `logger.warning(...)` went out through
    `logging.lastResort`, unformatted. That mattered most on the one path this
    project has already decided cannot be defended any other way: SPEC §4.5's
    fifth residual concludes that for an external writer this app can neither
    block nor warn about, the ONLY mitigation is the INFO line a successful
    capture leaves. Measured before this existed: that line reached stderr 0/1
    with MCP off and 1/1 with MCP on -- because `mount_mcp()` imports
    `moziwiki.mcp_server`, whose module-scope `MCPServer(...)` calls the SDK's
    `configure_logging()`, which calls `basicConfig` as a side effect. The
    audit trail for silent data loss was switched on by whether
    `WIKI_MCP_TOKEN` happened to be set.

    Called at IMPORT time, not from the lifespan/startup hook, because
    `basicConfig` no-ops once the root logger has handlers -- so this has to
    run BEFORE `mount_mcp()` below, or the SDK's `basicConfig` wins and the
    format and level are its choice, not `WIKI_LOG_LEVEL`'s. A startup hook is
    two steps too late: the import has already happened by then.

    `force=` is deliberately NOT passed. uvicorn does not touch the root
    logger, so there is nothing of its to stomp; and a wrapper that has
    installed its own root handler has done so on purpose and should keep it.
    The counterweight is real, though: `simple_rcs/simple_rcs_gpg.py` already
    calls `basicConfig` at import time (guarded on `logging.root.handlers`,
    and not on this app's import path today -- checked). `main.py` imports the
    routers, and through them `storage.local` and `simple_rcs`, ~150 lines
    ABOVE this call. If anything up there ever starts configuring the root
    logger, this call becomes a silent no-op and `WIKI_LOG_LEVEL` becomes a
    dead setting. That is why the guard test in `tests/test_main.py` asserts
    the logger NAME in the output and not merely that some line appeared.
    """
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """This app's own lifespan: runs the MCP session manager iff MCP is on.

    `AsyncExitStack` rather than a bare `async with`, so the not-mounted
    case (no `WIKI_MCP_TOKEN`) doesn't start a session manager for a server
    nothing can reach.
    """
    async with contextlib.AsyncExitStack() as stack:
        # `get_settings()` rather than the module-level `_settings` below:
        # this function is defined before that assignment runs, and while
        # the late binding would happen to work (nothing calls this until
        # startup, long after import), depending on that is a trap for
        # whoever next reorders this file. It's `lru_cache`d, so this is
        # the same object, not a second validation pass.
        settings = get_settings()
        # Here so that a plugin that cannot be loaded is in the log from the start.
        load(settings.plugin_dir)
        if settings.mcp_token:
            await stack.enter_async_context(mcp_session_manager())
        if settings.reconcile_on_startup:
            await _reconcile_on_startup(settings)
        yield


async def _reconcile_on_startup(settings: Settings) -> None:
    """One `reconcile()` sweep at boot, when `WIKI_RECONCILE_ON_STARTUP`.

    Startup is when a sweep is most likely to find something: while the app
    was down, nothing was capturing edits made in Obsidian or synced in from
    elsewhere. See `Settings.reconcile_on_startup` for why this is opt-in.

    `run_in_threadpool` because `reconcile()` is blocking file I/O and this
    is the event loop -- the same reason every route that touches storage is
    a plain `def` (see storage/base.py's module docstring). A sweep over a
    large wiki would otherwise stall the loop before it ever serves a
    request.

    Every failure is caught and logged, deliberately including bare
    `Exception`: a sweep is a REPAIR, and a repair that couldn't run is not
    a reason to refuse to serve the wiki. Raising here would abort the
    lifespan and take the whole app down over pages that are, at worst,
    exactly as un-captured as they were a moment ago. The one thing that
    must not happen is failing silently, hence the log.
    """
    storage = await get_storage(settings)
    try:
        report = await run_in_threadpool(storage.reconcile)
    except Exception:
        logger.exception("startup reconcile failed -- serving the wiki anyway; run POST /reconcile to retry")
        return
    logger.info(
        "startup reconcile: scanned %d page(s), captured %d out-of-band edit(s), skipped %d, failed %d",
        report.scanned,
        len(report.captured),
        len(report.skipped),
        len(report.failed),
    )


app = FastAPI(
    title="MoziWiki",
    description="File-system-backed wiki, version-controlled per page with git or SimpleRCS.",
    version=__version__,
    lifespan=_lifespan,
)
# Gives every GET route in this app (including /health, below) correct
# HTTP HEAD support -- round 38, see routing.py's own docstring for the
# finding this fixes and why it's done here, at the ASGI layer, rather
# than by adding "HEAD" to each route's own declared methods (that first
# approach broke OpenAPI schema generation instead).
app.add_middleware(HeadAsGetMiddleware)
# Refuses a state-changing request the browser itself reports came from
# another site -- round 56, see CrossSiteWriteGuard's own docstring for the
# measurement (`POST /assets` 201 with the file stored, `POST /reconcile`
# 200 with an `(external edit)` version committed, both from
# `https://evil.example`) and for why the header read is `Sec-Fetch-Site`
# and not `Origin`. There is deliberately NOTHING to configure: no
# `Settings` field, no env var, no allowlist -- an origin check behind a
# TLS-terminating proxy could only ship defaulted off.
#
# AFTER HeadAsGetMiddleware, and that ordering is load-bearing:
# `add_middleware` PREPENDS, so the class added last ends up OUTERMOST.
# This guard therefore sees the method the client actually sent, before
# HeadAsGetMiddleware rewrites a HEAD into a GET -- which matters not for
# HEAD itself (safe either way) but because a guard that ran underneath a
# method rewrite would be reasoning about a method nobody sent.
#
# Placed here rather than below `get_settings()` because it reads no
# settings at all; nothing about it has to wait for `_settings`.
app.add_middleware(CrossSiteWriteGuard)

# Fail fast: get_settings() is otherwise only ever constructed lazily, on
# whichever request first happens to hit a route that depends on it (via
# FastAPI's Depends chain) -- so a bad WIKI_* env var (e.g. one that trips
# config.py's history_dirname/root validators) wouldn't be caught until
# then. Found auditing this: with no eager call anywhere, the process
# started up fine, /health reported 200 the whole time, and every real
# route 500'd with a bare, undetailed pydantic ValidationError -- nothing
# pointed an operator at the actual misconfigured env var short of reading
# a traceback off the first real request. get_settings() is lru_cache'd
# (see config.py), so calling it here doesn't do the validation work
# twice -- it just moves *when* it happens, from "first real request" to
# "process start", where a bad config now crashes the import with
# pydantic's own clear error instead.
_settings = get_settings()

# First thing after the settings exist, and before `mount_mcp()` below --
# see `_configure_logging`'s docstring for both halves of why the position
# is load-bearing.
_configure_logging(_settings.log_level)

# Extends the SAME fail-fast guarantee above to the FILESYSTEM, not just
# the WIKI_* env vars' string form -- found auditing this in round 39:
# get_settings() alone never touches disk at all, so a WIKI_ROOT pointing
# at a plain file instead of a directory, or at a dangling symlink (an
# unmounted backing volume going away -- a realistic operational event
# for this module's own documented Dropbox/JuiceFS-style mounts, not a
# contrived one), let the process start up cleanly and /health report 200
# the whole time regardless -- the exact failure shape the comment above
# already claims is eliminated, just for a filesystem-shaped
# misconfiguration class get_settings() was never able to catch in the
# first place. `_local_storage()` is the same `lru_cache`'d factory
# `get_storage()`'s own DI dependency calls, keyed on the identical
# `(root, history_dirname)` pair -- so this doesn't construct a second,
# throwaway storage instance; it's the SAME one every request will go on
# to use. `isinstance` guarded, not a bare call, in case a future non-
# local `WikiStorage` implementation (this app's own interface already
# anticipates one -- see storage/base.py) has no equivalent filesystem-
# usability concept to check eagerly here at all.
_storage = _local_storage(str(_settings.root), _settings.history_dirname, _settings.engine, _settings.rcs_dir)
if isinstance(_storage, LocalFileStorage):
    _storage.check_usable()

# Mounted only when a token is configured -- see Settings.mcp_token for why
# this fails closed instead of inheriting the rest of the app's POC-scope
# "no auth yet". Imported lazily, inside the branch, so a deployment that
# doesn't use MCP doesn't pay the import (the `mcp` package pulls in its own
# transport/validation stack) and, more usefully, so a broken MCP module
# can't take down a wiki that isn't serving MCP at all.
if _settings.mcp_token:
    mount_mcp(app, _settings.mcp_token, _settings.mcp_allowed_hosts)

register_exception_handlers(app)
app.include_router(pages_router)
app.include_router(wiki_router)
app.include_router(assets_router)
app.include_router(views_router)

# App-owned static assets (vendored JS, etc.) -- distinct from `/assets`,
# which serves *wiki content* (images living under WIKI_ROOT) via
# LocalFileStorage's path validation. This is a fixed directory shipped
# with the package itself, not user data, so a plain StaticFiles mount is
# the right tool: no page-path validation to reuse, nothing to guard
# against a future non-local storage backend for (see assets.py's
# docstring on that distinction). See moziwiki/static/vendor/README.md for
# what's in here and why it's vendored instead of CDN-loaded.
#
# Since round 56 this directory also holds a FIRST-PARTY asset, not only
# vendored bundles: `wiki.css`, the global stylesheet every page links
# (`base.html`). `templating.py` reads that file at import to fingerprint
# the URL and to give the ~8 CSS guards something to assert against, so
# the two halves have to agree about where it is -- hence
# `templating.STATIC_DIR` below rather than a second
# `Path(__file__).parent / "static"` spelled out here. A disagreement
# between two such spellings would not raise: the mount would serve one
# directory, the pages would link into the other, and every screen would
# render UNSTYLED with a 404 nothing on the server sees.
#
# `moziwiki/static/` (including the vendored cytoscape.min.js the graph
# view's `<script>` tag hard-codes a path to) MUST stay `git add`ed:
# StaticFiles defaults `check_dir=True`, which raises a bare RuntimeError
# at *import time* -- before uvicorn even starts serving -- if this
# directory is missing. Found auditing this in round 12: the directory was
# untracked (`git status` showed it as `??`) while this very mount line
# was only a working-tree change, not yet in any commit -- individually
# harmless (HEAD had neither), but combining and pushing them without
# separately remembering to `git add moziwiki/static/` (invisible to
# `git add -u`/`git commit -a` precisely because it's untracked) would
# have broken every fresh clone/CI checkout of this branch at process
# startup.
#
# No `Cache-Control` on this mount, deliberately -- not an oversight, and
# not a follow-up to pick up later. StaticFiles already sends `ETag` and
# `Last-Modified` and answers `If-None-Match` with a 304, and the URLs
# under here are NOT content-addressed: `/static/vendor/mermaid.min.js`
# and `cytoscape.min.js` are hard-coded in the templates, so a blanket
# max-age would pin a vendor bump inside every warm cache with no way to
# bust it. `wiki.css` gets its freshness from `templating.CSS_URL`'s
# `?v=<content hash>` instead, which is per-asset and changes with the
# bytes.
app.mount("/static", StaticFiles(directory=templating.STATIC_DIR), name="static")

if _settings.theme_dir:
    # Here so that a theme that would break every page stops the start instead.
    templating.use_theme(_settings.theme_dir, _storage)
    # Only `static/`: the templates beside it are not for visitors to read.
    if (_settings.theme_dir / "static").is_dir():
        app.mount("/theme", StaticFiles(directory=_settings.theme_dir / "static"), name="theme")


@app.get("/health", tags=["meta"])
def health(settings: Annotated[Settings, Depends(get_settings)]) -> dict[str, str]:
    """Liveness, plus whatever the vault snapshot tool last reported.

    The snapshot report NEVER changes the status code. Health is about whether
    this process can serve the wiki, and failing the check because a backup is
    behind would take a working wiki out of a load balancer to report a problem
    that has nothing to do with serving -- the same reasoning that keeps a
    failed startup reconcile from blocking startup.

    A plain `def`, NOT `async def` -- found auditing this in round 49, and it
    is the same rule `routers/pages.py` states for every route that touches
    storage (see `storage/base.py`'s module docstring): FastAPI runs a sync
    route in the threadpool and an `async def` one ON THE EVENT LOOP, and
    `read_snapshot_status()` below is blocking filesystem I/O
    (`Path.read_text`). As a coroutine this was the ONE route in the app that
    paid for that read with the whole loop, and `_reconcile_on_startup` above
    already wraps the same class of call in `run_in_threadpool` for the same
    reason. The deployment that makes it bite is the one this repo documents
    everywhere else (`storage/local.py`, `StorageAccessError`, `config.py`): a
    Dropbox/FUSE/network `WIKI_ROOT` that stalls on a read. Measured against
    the real app with a 2.0 s stall in that read: a `GET /pages` issued 0.25 s
    after the probe did not begin until 2.03 s, i.e. the liveness endpoint a
    load balancer hits on a timer froze every other request in the single
    worker. As a plain `def` the same measurement puts that `GET /pages` back
    at 0.25 s -- it never waits on the probe at all. The same file is read on
    every HTML page render too (`templating.snapshot_banner()`, a Jinja global
    `base.html` calls once per render), and those routes were always sync, so
    that read has only ever cost the one request.

    That last measurement is one probe, and round 52 measured what happens at
    forty. A sync route does not stop blocking; it moves the block from the
    event loop onto a threadpool token, and anyio's default thread limiter
    holds exactly 40 tokens per event loop -- shared by every sync route in
    this app AND by `mcp_server._run`'s `anyio.to_thread.run_sync`. Re-run
    against the real app with the same 2.0 s stall, N concurrent `GET /health`
    then one `GET /pages` issued 0.25 s later: N=1 finished at 0.255 s, N=20
    at 0.254 s, N=39 at 0.254 s, **N=40 at 2.028 s**, N=60 at 2.040 s. A sharp
    step, not a slope. So what the round-49 fix bought is a threshold of 40
    concurrent probes where there used to be one -- not the removal of the
    threshold, which is how the paragraph above reads on its own.

    Forty is reachable without an attacker, and by this endpoint alone:
    `/health` is the one route here called unattended on a timer, the
    deployment that stalls the read is exactly the Dropbox/FUSE/network
    `WIKI_ROOT` named above, and the probes in flight are
    `stall_duration / probe_interval`, which climbs on its own for as long as
    the mount is unwell (a 200 s stall against a 5 s liveness interval is 40).
    Closing that would mean not reading the file per probe at all -- caching
    the snapshot status, or serving liveness without touching storage -- and
    that is a behaviour change to what `/health` reports, not a `def`/`async
    def` question. `tests/test_main.py` pins the 40 so the arithmetic above
    fails rather than rots if anyio's default ever moves.
    """
    snapshot = read_snapshot_status(settings.root, stale_after_hours=settings.snapshot_stale_after_hours)
    body = {"status": "ok", "snapshot": snapshot.state, "snapshot_detail": snapshot.headline}
    if snapshot.last_success is not None:
        body["snapshot_last_success"] = snapshot.last_success.strftime("%Y-%m-%dT%H:%M:%SZ")
    return body
