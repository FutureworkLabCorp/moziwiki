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
    # Only ever meaningful on `write_page()`'s own return value -- `False`
    # (its default) everywhere else (`read_page()`/`get_version()`, which
    # are always reading something that already exists, so "was this call
    # itself the one that created it" doesn't apply). True when the live
    # page did NOT exist immediately before this write -- see
    # `write_page()`'s own docstring (storage/base.py's abstract method)
    # for the round-39 finding this closes: the router used to derive
    # created-vs-updated via a SEPARATE `storage.page_exists(path)` call
    # made BEFORE `write_page()`, racing a concurrent write to the same
    # brand-new path -- two concurrent unconditional creates could both
    # observe "doesn't exist yet" and both report 201, even though the
    # second one silently overwrote the first's freshly-created page.
    # Computed by `write_page()` itself, under its own per-page lock, from
    # the SAME atomic existence check it already needed for its own
    # precondition/version logic -- not a second, separately-racing check.
    created: bool = False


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
class Diff:
    """A diff between two versions of one page -- `diff_versions()`'s own
    return value.

    `path` is the RESOLVED, canonical path (see `PageContent.path`'s own
    sibling docstrings across this module on why every entry point built
    on `_normalize_rel_path()`'s alias-canonicalization reports this
    identity, not whatever alias the caller happened to name the page
    by), computed by `diff_versions()` itself under the SAME per-page
    lock acquisition it already needs for its own version/corruption
    checks -- not a separate call a caller might make before or after
    this one.

    Found auditing this in round 42: before this fix, `diff_versions()`
    returned a bare `str` (just the diff text), so a caller needing the
    canonical path too (`routers/pages.py`'s own `GET /pages/{path}/diff`
    -- every sibling endpoint reports the canonical identity, see that
    route's own extensive docstring) had no way to get it from this call
    alone, and had to make a SEPARATE `get_version(path, a)` call first --
    round 41 already fixed the resulting TOCTOU once (reusing that call's
    OWN canonical path for the second, `diff_versions()`, call instead of
    re-resolving the raw alias independently) but couldn't close it
    completely: the two calls still acquired the per-page lock
    SEPARATELY, leaving a narrow window (an admin retargeting a symlink
    at the ALREADY-canonical location between the two lock acquisitions
    -- an unlikely but real scenario, this module's own docstring already
    treats ordinary filesystem changes as routine, not requiring an
    attacker) where they could still resolve to two different physical
    pages. Returning the canonical path directly from `diff_versions()`
    itself -- which was ALREADY computing it internally as `rel_path`,
    just never surfacing it -- lets the router make exactly ONE storage
    call for the whole operation, closing this completely rather than
    narrowing it further."""

    path: str
    diff: str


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
    otherwise it's the link text as typed, normalized via
    `markup.normalize_wikilink_target` (a `.md` suffix appended if not
    already present, checked case-insensitively) — the same normalized
    form is also what's listed in `LinkGraph.unresolved` — mirroring
    Obsidian's graph view, where a link to a note that doesn't exist yet
    still draws an edge to a distinct (dashed/hollow) node for that name,
    rather than being dropped. Not the raw literal text (this docstring
    said "literal link text as typed" until round 9's audit found it
    stale): `[[Missing]]` and `[[Missing.md]]` are the same missing page in
    every other part of this app, and normalizing here is what makes them
    collapse to the one graph node they actually are instead of two."""

    source: str
    target: str


@dataclass(frozen=True, eq=False)
class LinkGraph:
    """Wiki-wide node/edge graph for the graph view.

    `nodes` are every existing page path; `unresolved` are distinct
    [[wikilink]] targets nothing existing matches. Self-links are omitted
    (a page linking to itself adds no information to a graph). Computed on
    the fly by scanning every page once, same as `get_backlinks` — see
    LocalFileStorage.get_link_graph for the cost/simplicity trade-off.

    `page_tags` maps each node in `nodes` to its sorted tags (inline
    `#tag` + frontmatter `tags:`, via `markup.extract_tags` — same merged
    set the `/tags/{tag}` index uses, see markup.py). Pages with no tags
    are omitted rather than mapped to `[]`, so `len(page_tags)` is a cheap
    "how many pages are tagged at all" count. Kept alongside the graph
    (not a separate endpoint) so the graph view can render tags as their
    own nodes without a second wiki-wide scan.

    `eq=False`: every field here is a list or dict, so the field-value
    `__eq__`/`__hash__` pair `@dataclass(frozen=True)` generates by default
    would make instances *look* hashable (frozen usually implies it) while
    actually raising `TypeError: unhashable type: 'list'` the moment
    anything tried to hash one — `frozen` alone doesn't imply hashable
    when the fields themselves aren't. Nothing hashes or `==`-compares a
    `LinkGraph` today (callers only read `.nodes`/`.edges`/etc., see
    routers/wiki.py and routers/views.py), so this is a correctness fix
    for the class's own contract, not a behavior change any caller
    depends on."""

    nodes: list[str]
    unresolved: list[str]
    edges: list[GraphEdge]
    page_tags: dict[str, list[str]]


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
        unless it's satisfied by the page's current version (optimistic
        concurrency on update) -- per RFC 7232 §3.1's If-Match grammar, not
        plain string equality: either the literal wildcard `"*"` (matches
        any existing version -- i.e. "this page must currently exist, in
        any state"), or a comma-separated list of one or more entity tags,
        satisfied if the current version equals ANY of them (a real client
        sends this shape after racing concurrent edits and being willing to
        overwrite any version it's seen). See
        `LocalFileStorage._if_match_satisfied` for the reference
        implementation this contract describes.
        `if_none_match`: same RFC 7232 §3.2 `1#entity-tag` grammar as
        `if_match` above, evaluated with the opposite pass/fail sense
        (found auditing this in round 39 -- an earlier version of this
        docstring claimed only the wildcard `"*"` had any effect here,
        which was never actually true of the reference implementation, see
        `LocalFileStorage._if_none_match_satisfied`): given as `"*"`, the
        write is rejected with `PageConflictError` if the page already
        exists at all (create-only); given as one or more specific
        entity-tags, rejected if the page's current version matches ANY of
        them.

        The returned `PageContent.created` is `True` iff the live page did
        NOT exist immediately before this call -- computed atomically,
        under whatever per-page lock the implementation already holds for
        its own precondition/version logic, not via a separate check a
        caller might make before calling this method (see `created`'s own
        docstring, PageContent, for the round-39 race that guarantee
        closes).
        """
        ...

    @abstractmethod
    def delete_page(self, path: str, *, author: str, if_match: str | None = None) -> None:
        """Removes the live page.

        Its `.srcs` history is intentionally kept (with a tombstone commit)
        so `get_history()` still reflects the deletion — see GPC-188 notes.
        If the page had no history yet at all (its file existed on disk but
        was never written through `write_page` -- see `LocalFileStorage`'s
        module docstring on files placed directly under the storage root),
        implementations should seed one real version with the page's
        current content before the tombstone, so this guarantee holds even
        then rather than leaving a "deleted" entry with nothing behind it.

        `if_match`: same RFC 7232 §3.1 grammar as `write_page`'s parameter
        of the same name -- `"*" / 1#entity-tag`. If given and the page's
        current version doesn't satisfy it, implementations must raise
        `PageConflictError` instead of performing the deletion (found
        auditing this in round 19: DELETE had no precondition support at
        all, unlike PUT's elaborate If-Match/If-None-Match implementation,
        so a second editor's concurrent, unseen-by-the-deleting-client
        edit could be silently discarded by a delete with zero protection).
        """
        ...

    @abstractmethod
    def get_history(self, path: str, limit: int | None = None) -> list[HistoryEntry]: ...

    @abstractmethod
    def get_version(self, path: str, version: str) -> PageContent: ...

    @abstractmethod
    def diff_versions(self, path: str, version_a: str, version_b: str) -> Diff:
        """Returns `Diff` -- BOTH the resolved canonical path AND the diff
        text -- not a bare `str`, as of round 42; see `Diff`'s own
        docstring for the TOCTOU this closes completely (rather than the
        narrower fix round 41 already applied) by letting a caller get
        everything it needs from this ONE call, under this ONE lock
        acquisition."""
        ...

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
        (docs/SPEC.md §5.3); added as a graph view alongside it."""
        ...
