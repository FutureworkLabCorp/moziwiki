# syntax=docker/dockerfile:1

# ---- build -----------------------------------------------------------------
#
# Both stages start from the SAME `python:3.13-slim-bookworm`, and uv is
# copied in as a binary rather than used as the base image. That is not a
# style preference: a virtualenv records an absolute path to the interpreter
# that created it, so a venv built against uv's own managed Python does not
# work once copied into an image that doesn't have it. Same base both sides
# means `/app/.venv` keeps working, and the runtime image never carries uv.
FROM python:3.13-slim-bookworm AS build

# Pinned. `:latest` here would make the build non-reproducible in exactly
# the way uv.lock exists to prevent.
COPY --from=ghcr.io/astral-sh/uv:0.7.16 /uv /usr/local/bin/uv

# Both are required, not incidental. `git`: SimpleRCS is a git dependency
# pinned to a commit (see pyproject.toml), so resolving it needs a git
# client. `build-essential`: it ships no wheel, so pip builds it from source
# and its build backend shells out to a compiler -- without this the build
# fails with a bare `No such file or directory: 'gcc'` that reads like a
# broken image rather than a missing toolchain.
#
# Both stay in THIS stage. The runtime image below has neither, which is
# most of the size difference and removes a compiler from the thing that
# faces the network.
RUN apt-get update \
    && apt-get install --no-install-recommends -y git build-essential \
    && rm -rf /var/lib/apt/lists/*

ENV UV_COMPILE_BYTECODE=1 \
    # Cache and target are on different mounts once the cache below is in
    # play; hardlinking across them fails, and uv falls back with a warning
    # on every build. Say what we mean instead.
    UV_LINK_MODE=copy \
    # Use the interpreter this image already has. Left to itself uv may
    # fetch its own standalone build, which is the venv-path problem
    # described above, reintroduced.
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Manifests only, before the source. This is the whole point of the split:
# dependency resolution is the slow step (a git clone among them), and it
# only needs to re-run when these two files change -- not on every edit to a
# template. `--frozen` refuses to update uv.lock, so a drifted lockfile
# fails the build instead of silently resolving to something else.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

# ---- runtime ---------------------------------------------------------------
FROM python:3.13-slim-bookworm AS runtime

# WIKI_VERSIONING=git runs it; a GitHub Wiki checkout fails at startup without it.
RUN apt-get update \
    && apt-get install --no-install-recommends -y git \
    && rm -rf /var/lib/apt/lists/*

# Non-root. The UID is fixed and stated because it has to match on the other
# side of a bind mount: a host directory mounted at /data is owned by
# whatever the host says, and the container cannot chown it. For a bind
# mount, `chown -R 10001:10001` it on the host (or run compose with
# `user: "$(id -u):$(id -g)"`). A named volume needs nothing -- Docker seeds
# it from the image, ownership included.
RUN groupadd --system --gid 10001 wiki \
    && useradd --system --uid 10001 --gid wiki --no-create-home wiki

WORKDIR /app

COPY --from=build --chown=wiki:wiki /app/.venv /app/.venv
# `wiki_api/` in full, not just the *.py: `main.py` mounts
# `wiki_api/static/` with StaticFiles' default `check_dir=True`, which
# raises at IMPORT time if the directory is missing -- the container would
# die on startup rather than 404 a script. It carries the vendored
# cytoscape/mermaid bundles (~3.8MB), which is most of this layer.
COPY --chown=wiki:wiki wiki_api/ ./wiki_api/

# The wiki itself: live pages plus their `.srcs` histories. Created here so a
# NAMED volume inherits this ownership when Docker seeds it; a bind mount
# keeps the host's, see the useradd comment above.
RUN install -d -o wiki -g wiki /data

ENV PATH="/app/.venv/bin:$PATH" \
    # `package = false` in pyproject.toml -- this is an application, not an
    # installed distribution, so `import wiki_api` resolves via the working
    # directory rather than site-packages.
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    WIKI_ROOT=/data

VOLUME ["/data"]
EXPOSE 8000
USER wiki

# stdlib urllib, not curl/wget: neither is in `-slim`, and adding a package
# to the runtime image to check one URL is a poor trade. `/health` is
# always a 200 -- it does touch WIKI_ROOT, reading
# `.vault-snapshot-status.json` once per probe (corrected in round 47,
# where this said "no storage access"), but that read never raises and
# never changes the status code, so this still reports "the process is
# serving", not "the wiki is healthy" -- a WIKI_ROOT that goes unwritable
# mid-run is deliberately NOT covered here, because the app already
# fail-fasts on it at startup (see main.py's `check_usable()`).
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2).status == 200 else 1)"]

# ONE worker, deliberately -- and `--workers 1` is PASSED, not left to the
# default, because the default is not 1. Found auditing this in round 47:
# uvicorn reads `$WEB_CONCURRENCY` whenever the flag is absent
# (`uvicorn/config.py`: `if workers is None and "WEB_CONCURRENCY" in
# os.environ`), so this comment described a property the CMD below did not
# actually have. `compose.yaml` pins `WEB_CONCURRENCY: 1` and explains the
# same trap, but the IMAGE is what ships: a plain `docker run -e
# WEB_CONCURRENCY=4`, a Kubernetes manifest, or any platform that injects
# that variable as a convention (Heroku-style buildpacks do) silently got
# four processes racing over one WIKI_ROOT. An explicit flag wins over the
# env var, so the invariant now travels with the image instead of with one
# deployment file.
#
# `LocalFileStorage`'s per-page lock table lives on
# the instance, memoized per process (see wiki_api/dependencies.py), so it
# provides mutual exclusion only within a single process. Running
# `--workers N` would leave concurrent writes to the same page racing with
# no lock between them at all -- the ETag/If-Match preconditions would still
# catch a stale write, but two writes that both pass their preconditions
# could interleave inside SimpleRCS's own commit. Scale with more containers
# only if they don't share a WIKI_ROOT.
CMD ["uvicorn", "wiki_api.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
