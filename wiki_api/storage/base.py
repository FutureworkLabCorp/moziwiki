"""Storage-layer abstraction the routers depend on.

`LocalFileStorage` is the only implementation today (POC scope — GPC-186).
The interface is kept narrow and *synchronous* on purpose: FastAPI's
documented way to host blocking I/O (SimpleRCS operates on real file
handles) is a plain `def` path operation function, which FastAPI runs in a
threadpool automatically instead of blocking the event loop — see
https://fastapi.tiangolo.com/async/#path-operation-functions. Keeping this
interface sync means callers don't need to think about that; they just
avoid declaring their route as `async def`.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class PageContent:
    """A single version of a page, including its content."""

    path: str
    content: str
    version: str
    author: str
    date: str
    message: str = ""


@dataclass(frozen=True)
class PageInfo:
    """A page's identity, without content — used for tree/listing and
    recent-changes views (§4.3: recent-changes is just this, sorted by
    `date` and truncated — no separate storage)."""

    path: str
    version: str
    author: str
    date: str
    message: str = ""


@dataclass(frozen=True)
class HistoryEntry:
    """One row of a page's edit history (a SimpleRCS `log()` entry)."""

    version: str
    author: str
    date: str
    message: str = ""


@dataclass(frozen=True)
class GraphEdge:
    """One [[wikilink]] (or ![[embed]]) from `source` to `target`.

    `target` is `source`'s link resolved against real pages when possible;
    otherwise it's the literal link text as typed, which is then also
    listed in `LinkGraph.unresolved` — mirroring Obsidian's graph view,
    where a link to a note that doesn't exist yet still draws an edge to
    a distinct (dashed/hollow) node for that name, rather than being
    dropped."""

    source: str
    target: str


@dataclass(frozen=True)
class LinkGraph:
    """Wiki-wide node/edge graph for the graph view.

    `nodes` are every existing page path; `unresolved` are distinct
    [[wikilink]] targets nothing existing matches. Self-links are omitted
    (a page linking to itself adds no information to a graph). Computed on
    the fly by scanning every page once, same as `get_backlinks` — see
    LocalFileStorage.get_link_graph for the cost/simplicity trade-off."""

    nodes: list[str]
    unresolved: list[str]
    edges: list[GraphEdge]


class WikiStorage(ABC):
    """Storage backend contract used by the `/pages` router."""

    @abstractmethod
    def list_pages(self) -> list[PageInfo]: ...

    @abstractmethod
    def list_page_paths(self) -> list[str]:
        """Just the paths, no per-page history lookups.

        Cheaper than `list_pages()` for callers (wikilink resolution,
        backlinks) that only need to know what pages exist, not their
        metadata — avoids opening every page's `.srcs` file just to
        enumerate paths.
        """
        ...

    @abstractmethod
    def page_exists(self, path: str) -> bool: ...

    @abstractmethod
    def read_page(self, path: str) -> PageContent: ...

    @abstractmethod
    def write_page(
        self,
        path: str,
        content: str,
        *,
        author: str,
        message: str = "",
        if_match: str | None = None,
        if_none_match: str | None = None,
    ) -> PageContent:
        """Creates or updates a page.

        `if_match`: if given, the write is rejected with `PageConflictError`
        unless it equals the page's current version (optimistic concurrency
        on update).
        `if_none_match`: if given as `"*"`, the write is rejected with
        `PageConflictError` if the page already exists (create-only).
        """
        ...

    @abstractmethod
    def delete_page(self, path: str, *, author: str) -> None:
        """Removes the live page.

        Its `.srcs` history is intentionally kept (with a tombstone commit)
        so `get_history()` still reflects the deletion — see GPC-188 notes.
        """
        ...

    @abstractmethod
    def get_history(self, path: str, limit: int | None = None) -> list[HistoryEntry]: ...

    @abstractmethod
    def get_version(self, path: str, version: str) -> PageContent: ...

    @abstractmethod
    def diff_versions(self, path: str, version_a: str, version_b: str) -> str: ...

    @abstractmethod
    def get_backlinks(self, path: str) -> list[str]:
        """Paths of every page whose content links to `path` (§4.1: computed
        on the fly by scanning every page's raw content, no persisted
        index — see storage/local.py for the cost/simplicity trade-off)."""
        ...

    @abstractmethod
    def get_recent_changes(self, limit: int | None = None) -> list[PageInfo]:
        """Wiki-wide activity feed, newest first (§4.3: `list_pages()`
        sorted by date, not a separate log store)."""
        ...

    @abstractmethod
    def get_link_graph(self) -> LinkGraph:
        """Wiki-wide graph of every page-to-page [[wikilink]] — see
        `LinkGraph`'s docstring. Not part of the original 4-screen scope
        (docs/POC_SPEC.md §5.3); added as a graph view alongside it."""
        ...
