"""FastAPI application entrypoint for the wiki backend (GPC-188).

Run locally:
    uv run python -m uvicorn wiki_api.main:app --reload

Point it at a specific storage root (defaults to ./wiki_data):
    WIKI_ROOT=/path/to/wiki/data uv run python -m uvicorn wiki_api.main:app --reload
"""

from pathlib import Path

from fastapi import FastAPI
from starlette.staticfiles import StaticFiles

from wiki_api.config import get_settings
from wiki_api.dependencies import _local_storage
from wiki_api.errors import register_exception_handlers
from wiki_api.routers.assets import router as assets_router
from wiki_api.routers.pages import router as pages_router
from wiki_api.routers.views import router as views_router
from wiki_api.routers.wiki import router as wiki_router
from wiki_api.routing import HeadAsGetMiddleware
from wiki_api.storage.local import LocalFileStorage

app = FastAPI(
    title="SimpleRCS Wiki API",
    description="File-system-backed wiki, version-controlled per page with SimpleRCS (GPC-188 POC).",
    version="0.1.0",
)
# Gives every GET route in this app (including /health, below) correct
# HTTP HEAD support -- round 38, see routing.py's own docstring for the
# finding this fixes and why it's done here, at the ASGI layer, rather
# than by adding "HEAD" to each route's own declared methods (that first
# approach broke OpenAPI schema generation instead).
app.add_middleware(HeadAsGetMiddleware)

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
_storage = _local_storage(str(_settings.root), _settings.history_dirname)
if isinstance(_storage, LocalFileStorage):
    _storage.check_usable()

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
# docstring on that distinction). See wiki_api/static/vendor/README.md for
# what's in here and why it's vendored instead of CDN-loaded.
#
# `wiki_api/static/` (including the vendored cytoscape.min.js the graph
# view's `<script>` tag hard-codes a path to) MUST stay `git add`ed:
# StaticFiles defaults `check_dir=True`, which raises a bare RuntimeError
# at *import time* -- before uvicorn even starts serving -- if this
# directory is missing. Found auditing this in round 12: the directory was
# untracked (`git status` showed it as `??`) while this very mount line
# was only a working-tree change, not yet in any commit -- individually
# harmless (HEAD had neither), but combining and pushing them without
# separately remembering to `git add wiki_api/static/` (invisible to
# `git add -u`/`git commit -a` precisely because it's untracked) would
# have broken every fresh clone/CI checkout of this branch at process
# startup.
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


@app.get("/health", tags=["meta"])
async def health() -> dict[str, str]:
    return {"status": "ok"}
