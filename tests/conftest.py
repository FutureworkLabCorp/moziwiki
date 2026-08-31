"""Shared fixtures for wiki_api tests."""

# BEFORE importing anything from `wiki_api`: the suite runs against DEFAULT
# configuration, and nothing a developer has set for their own machine may
# reach it.
#
# The failure this prevents is specific and loud. A configured
# `WIKI_MCP_TOKEN` makes `wiki_api.main` mount the MCP app at import time,
# after which the second `TestClient` in the session dies on
# "StreamableHTTPSessionManager .run() can only be called once per instance"
# -- ~300 errors. Tests would pass on CI and fail on the machine that has a
# token, which is the worst version of a test suite.
#
# BOTH sources have to go, and clearing the file alone is not enough: an
# earlier version of this cleared only `WIKI_ENV_FILE` and the suite broke
# again the moment the variable was exported for real -- which is exactly
# what README tells people to do before launching an MCP client
# (`set -a; . ./.env; set +a`). Environment variables outrank the `.env`
# file, so the file guard never saw them.
#
# `os.environ`, not `monkeypatch`: this has to be in place before the import
# below, which happens at module load, long before any fixture runs.
import os

for _key in [k for k in os.environ if k.upper().startswith("WIKI_")]:
    del os.environ[_key]
os.environ["WIKI_ENV_FILE"] = ""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wiki_api import templating
from wiki_api.config import Settings, get_settings
from wiki_api.dependencies import _local_storage
from wiki_api.main import app


@pytest.fixture(scope="session", autouse=True)
def _the_suite_must_not_touch_the_real_vault() -> Iterator[None]:
    """Fails the session if anything under `./wiki_data` changed while it ran.

    Every fixture here points storage at a `tmp_path`, so this should be
    impossible -- and it happened anyway, which is why it is checked rather
    than assumed. The route in was a test that called `get_settings()`
    DIRECTLY to read a value: that BYPASSES `app.dependency_overrides` and
    returns the process's real configuration, whose `root` is `./wiki_data`.
    Re-overriding the dependency with a copy of that pointed the app at the
    developer's own vault for the rest of the test, which then wrote a page
    and its SimpleRCS history into a real repository.

    Nothing else could have caught it. The suite was green, the test asserted
    what it meant to assert, and the damage was two untracked files in a
    directory no assertion looks at. See `tests/test_editor.py::_test_settings`
    for the way to ask "what storage is THIS test using".

    Session-scoped, and a listing rather than a diff of contents: the point
    is a tripwire that costs one directory walk for the whole run, not a
    per-test snapshot of a vault this suite has no business reading at all.
    """
    vault = Path(__file__).resolve().parent.parent / "wiki_data"

    def inventory() -> set[str]:
        if not vault.exists():
            return set()
        return {str(path.relative_to(vault)) for path in vault.rglob("*")}

    before = inventory()
    yield
    added = sorted(inventory() - before)
    removed = sorted(before - inventory())
    assert not added and not removed, (
        f"the test suite modified the real vault at {vault} -- added {added}, removed {removed}. "
        "A test is reading `get_settings()` directly instead of the fixture's override."
    )


@pytest.fixture(autouse=True)
def _isolate_snapshot_banner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep `base.html`'s snapshot banner off the developer's real vault.

    The banner cannot use `Depends()` -- it is a Jinja global -- so it calls
    `get_settings()` directly and would otherwise read the actual `./wiki_data`
    during tests. Any test that renders a page would then depend on whether
    that vault's backup happened to be fresh, and would start failing the day
    it went stale. Confirmed reachable: an error page built with a bare
    `TestClient(app)` (as tests/test_errors.py does) rendered the banner from
    the real vault.

    Autouse, and pointed at a directory that does not exist, so the default for
    every test is "no snapshot configured" -- silence. `client` and
    `permissive_client` monkeypatch the same attribute afterwards to aim it at
    their own root; last write wins, which is the one they want.
    """
    monkeypatch.setattr(
        templating,
        "get_settings",
        lambda: Settings(root=tmp_path / "no-vault-here", history_dirname=".srcs"),
    )


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A TestClient wired to an isolated, per-test storage root.

    Overrides `get_settings` (FastAPI's documented pattern — see
    https://fastapi.tiangolo.com/advanced/settings/#settings-in-a-dependency)
    rather than env vars, and clears the `_local_storage` lru_cache so each
    test also gets its own `LocalFileStorage` instance (and lock table).
    """
    _local_storage.cache_clear()

    def _override_settings() -> Settings:
        return Settings(root=tmp_path / "wiki", history_dirname=".srcs")

    app.dependency_overrides[get_settings] = _override_settings
    # `base.html`'s snapshot banner cannot use Depends(), so it calls
    # get_settings() directly. Without this it would read the developer's real
    # ./wiki_data during tests, and an unrelated view assertion would start
    # failing the day that vault's backup went stale.
    monkeypatch.setattr(templating, "get_settings", _override_settings)
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        _local_storage.cache_clear()


@pytest.fixture
def permissive_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A `client` with `require_write_preconditions` turned OFF.

    For the handful of tests that specifically exercise what happens on an
    UNCONDITIONAL overwrite -- which the default configuration now rejects
    outright with 428, so those behaviours are unreachable through the
    normal fixture. Keeping them covered matters because the setting can be
    turned off (bulk import), and the guarantees underneath it -- notably
    `PageContent.created` being computed atomically, the round-39 fix --
    still have to hold when it is.
    """
    _local_storage.cache_clear()

    def _override_settings() -> Settings:
        return Settings(
            root=tmp_path / "wiki",
            history_dirname=".srcs",
            require_write_preconditions=False,
        )

    app.dependency_overrides[get_settings] = _override_settings
    # `base.html`'s snapshot banner cannot use Depends(), so it calls
    # get_settings() directly. Without this it would read the developer's real
    # ./wiki_data during tests, and an unrelated view assertion would start
    # failing the day that vault's backup went stale.
    monkeypatch.setattr(templating, "get_settings", _override_settings)
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        _local_storage.cache_clear()
