"""Shared fixtures for wiki_api tests."""

# BEFORE importing anything from `wiki_api`: the suite must not read a `.env`
# from the working directory. A developer's real one sets `WIKI_MCP_TOKEN`,
# which makes `wiki_api.main` mount the MCP app at import time, after which
# the second `TestClient` in the session dies on "StreamableHTTPSessionManager
# .run() can only be called once per instance". Tests would then pass or fail
# depending on an untracked file nobody thinks about -- and pass on CI while
# failing on the machine that has a token configured.
#
# `os.environ`, not `monkeypatch`: this has to be in place before the import
# below, which happens at module load, long before any fixture runs.
import os  # noqa: E402

os.environ["WIKI_ENV_FILE"] = ""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wiki_api.config import Settings, get_settings
from wiki_api.dependencies import _local_storage
from wiki_api.main import app


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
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
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        _local_storage.cache_clear()


@pytest.fixture
def permissive_client(tmp_path: Path) -> Iterator[TestClient]:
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
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        _local_storage.cache_clear()
