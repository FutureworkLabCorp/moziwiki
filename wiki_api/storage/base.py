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

import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from wiki_api import markup
from wiki_api.storage.exceptions import PAGE_LEVEL_READ_ERRORS


def _folded(text: str) -> str:
    """`text` reduced to the form `search()` compares on: NFC first, then case.

    Round 51. The NFC half is the one shared with everything else that puts
    two names next to each other -- `markup.build_target_index()`/
    `resolve_target_path()` and `unresolved_links()` above all normalize to
    NFC -- so the query, the path and the body line agree about composition
    and a decomposed spelling of a name matches a precomposed query for it.

    The `casefold()` half is `search()`'s ALONE, and this docstring used to
    say the wikilink resolver did it too, which would have been a decision
    nobody made: wikilink target resolution is deliberately case-SENSITIVE
    (the deferred GPC-191 question), and `markup.py` contains no `casefold`
    at all. `[[alpha]]` does not resolve `Alpha.md`; `search("alpha")` does
    find it. Anyone making a new matching surface consistent with "the way
    the others do it" must copy the NFC, not the case fold.
    """
    return unicodedata.normalize("NFC", text).casefold()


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
class SearchHit:
    """One page matching a `search()` query.

    `lines` is a `tuple`, not a `list`, deliberately: `frozen=True` makes
    dataclasses generate `__hash__`, which then blows up at runtime on a
    list field even though the class *looks* hashable -- exactly the trap
    `LinkGraph` below documents and sidesteps with `eq=False`. A tuple
    makes this genuinely hashable instead of merely appearing to be, and
    keeps `==` working (which `LinkGraph`'s way gives up).

    `unreadable` marks a page whose title matched but whose content could
    not be read (non-UTF-8, permissions, corrupted history). It is reported
    rather than silently dropped: the page really does exist and really
    does match, and a searcher who can't see it has no way to learn why.
    """

    path: str
    lines: tuple[str, ...]
    unreadable: bool = False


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


@dataclass(frozen=True, eq=False)
class MoveResult:
    """What `move_page()` did, and what it left for someone to deal with.

    `version` is the moved page's current version at its NEW path -- the
    history came with it, so this continues the page's existing numbering
    rather than restarting.

    `tombstone_version` is the version of the `[moved to ...]` commit left
    at the OLD path, so "where did this page go" has an answer for anyone
    who follows an old link or an old bookmark.

    `backlinks` are the pages that linked to the page under its old name.
    They are reported ALWAYS, whether or not they were rewritten: with
    `rewrite_links` off they are the pages whose links just went red, and
    with it on they are what was touched. `rewritten` is the subset that
    actually changed -- a page can be a backlink and still not be rewritten
    because nothing needed rewriting (it links via an alias, its only mention
    is inside a code block, the link text was already correct) OR because
    rewriting it FAILED. The implementation swallows a per-page failure and
    leaves that page out of `rewritten`, which is the only signal it has; the
    move itself still answers 200 and has no failure channel of its own, so
    a caller cannot tell the two apart from this object. Round 52 wrote the
    second reason down because listing only the benign ones read as a
    guarantee: an inner write racing an external save -- an ordinary
    Obsidian autosave, now that `LiveFileChangedError` exists -- leaves a
    backlink un-rewritten with its link still red, and (worse) leaves that
    page's history holding a `[link] old -> new` version whose content was
    never written to disk. Treat a short `rewritten` as "check these", not
    as "these did not need it".

    `eq=False` for the same reason `LinkGraph` documents: list fields make
    the `__hash__` that `frozen=True` generates a runtime trap.
    """

    path: str
    old_path: str
    version: str
    tombstone_version: str
    backlinks: list[str]
    rewritten: list[str]


@dataclass(frozen=True)
class ReconcileFailure:
    """One page `reconcile()` could not finish, and why.

    Reported rather than raised: a sweep exists to make the wiki converge,
    and one unreadable page must not stop the other hundred from being
    captured. `reason` is the storage error's own client-facing message.
    """

    path: str
    reason: str


@dataclass(frozen=True, eq=False)
class ReconcileReport:
    """What one `reconcile()` sweep found and did.

    `captured` are pages whose live file disagreed with history and has
    now been committed as a version of its own -- each `PageInfo` is that
    new version, so the caller can show exactly what was recorded.
    `skipped` are pages whose live file could not be read as text
    (non-UTF-8); they are left alone by design, see `write_page`'s own
    contract. `failed` are pages that errored.

    `scanned` counts pages examined, so `scanned - len(captured) -
    len(skipped) - len(failed)` is the number already in sync -- normally
    all of them. A sweep that captured nothing is the expected steady
    state, not a no-op worth hiding.

    `eq=False` for the same reason `LinkGraph` above documents: list
    fields make the `__hash__` that `frozen=True` generates a runtime trap
    rather than a usable one.
    """

    scanned: int
    captured: list[PageInfo]
    skipped: list[str]
    failed: list[ReconcileFailure]


@dataclass(frozen=True, eq=False)
class OrphanReport:
    """Attachments in the Vault that no page embeds.

    ADVISORY. This names attachments for which no reference was FOUND -- not
    attachments proven unused. The distinction is the most important thing on
    this class, and it is not humility for its own sake: four review rounds
    turned up sixteen distinct ways a file a page was actively displaying
    reached this list, every one a spelling or a filesystem alias nobody had
    thought of, three of them introduced by the fixes for earlier ones.

    That history is what the current design answers. References are read from
    the RENDERED page rather than guessed from its source, so "in use" means
    "a browser fetches it", which is the same question `/assets/*` answers and
    cannot drift from the renderer. What remains unprovable is the rest of the
    world: a file this scan never opens, a reference added a second after the
    snapshot, a consumer of the vault that is not this wiki.

    So a caller MUST treat an entry as a candidate to check, never as a
    verdict. Attachments have no version history (SPEC section 4.10 D10), which
    makes acting on a wrong entry unrecoverable here -- and is why the
    conservative direction is taken everywhere a judgement call arises.

    `complete` covers ONE class of incompleteness -- pages whose content this
    call could not read -- and that is narrower than it sounds, so do not read
    `complete: true` as a guarantee. Two limits survive it:

    - A reference can live in a file this scan never opens. Only `.md` pages
      are read; a `.canvas`, a `.txt`, or a `NOTES.MD` whose suffix case keeps
      it out of the page listing is never examined, so an embed written inside
      one is invisible here. Those files are not themselves listed as orphans
      -- `orphans` covers only what this wiki can actually show, since
      recommending the deletion of an Obsidian Canvas nobody here can even
      serve would be a category error -- but a file only THEY reference still
      looks unused.
    - The answer is point-in-time. It is computed from a snapshot, and a page
      saved in Obsidian a second later can start using a file this report
      already called an orphan.

    Both are the report being wrong in the dangerous direction, so they are
    stated here rather than left for a reader to discover.

    `complete` is stated, not left to be derived from `unscanned`. Its
    neighbour `ReconcileReport` documents `in_sync` as a subtraction the
    caller performs, and two consumers duly reimplemented that subtraction --
    which is fine until a field is added and both are quietly wrong. A
    property this dangerous to get wrong is carried, not recomputed.

    `unscanned` names the pages this call could not fully examine -- unreadable
    as text, dropped once the aggregate scan budget was spent, too large to
    render, a render that failed, a render that exhausted the scan-wide
    transclusion budget, or a page gone from disk between the list-pages
    snapshot and its read (round 46 -- a delete and a rename look identical
    from here, so both land here; see `LocalFileStorage.orphaned_assets()`'s
    own loop). In each case some of their references were never seen, so an
    attachment only THEY use can look unreferenced. Names rather than a
    count, because the useful next action is to go look at them. A page can
    appear in `unscanned` and still be counted in `scanned`: the raw-text
    sweeps run either way and may have contributed references.

    An AMBIGUOUS embed counts as referencing every candidate it could name,
    not none of them -- see `markup.asset_candidates`. Rendering refuses to
    choose between two same-named attachments; deletion must not read that
    refusal as "neither is used".

    `eq=False` for the same reason `LinkGraph` above documents.
    """

    orphans: list[str]
    assets: int
    scanned: int
    unscanned: list[str]
    complete: bool


#: What `external_changes()` concluded about one orphaned history. A closed
#: set, spelled as one -- `snapshot_status.State` is the same shape for the
#: same reason: the value crosses the JSON boundary and reaches an agent, so
#: the contract should be checkable rather than described in prose.
ExternalChangeVerdict = Literal["deleted", "renamed", "unclear"]

#: Which of `resolve_target_path()`'s two `min()` calls decides a target.
AmbiguousTargetKind = Literal["filename", "alias"]


@dataclass(frozen=True)
class ExternalChange:
    """One page whose history survives but whose live file does not.

    This is history with nothing pointing at it -- `<root>/.srcs/foo.md.srcs`
    with no `<root>/foo.md`. Reaching that state through the wiki is normal
    and is NOT reported here: `delete_page()` leaves a `[deleted]` tombstone
    and `move_page()` leaves `[moved to <dest>]`, both of which say what
    happened. What this class names is the case where nobody said anything --
    the file went away in Obsidian, in Finder, or in a sync client, and the
    only remaining evidence is a history that no longer has a page.

    `verdict` is a GUESS, and the field is named to keep that in view:

    - `"deleted"` -- nothing live has this content, so the page most likely
      just went away.
    - `"renamed"` -- exactly one live page holds byte-identical content and
      looks new, so this history most likely belongs at `moved_to`. Renaming
      outside the wiki is strictly worse than deleting (SPEC section 9.3 G3):
      the old history is orphaned AND a competing chain starts at the new
      path AND every backlink still names the dead one.
    - `"unclear"` -- more than one candidate, or a candidate this cannot
      responsibly claim. `reason` says which.

    A verdict is never acted on here. `reason` carries the sentence a person
    needs to decide, because the fix differs completely between the two:

    - `deleted` is ONE `delete_page()` call with no `if_match`. It records a
      real tombstone on the orphaned history and nothing else -- there is no
      file left to remove. Send no precondition: this page has no live
      representation, so no `If-Match` value can be satisfied and every one
      of them is a `PageConflictError` (412), the wildcard `"*"` included.
    - `renamed` is a `move_page()`, but NOT from the reported path as it
      stands: that path has no live file either, so calling it there raises
      `PageNotFoundError`. Put the file back under its old name first --
      outside the wiki, the same way it left -- and then move it. If the
      destination already picked up a capture commit from a `reconcile()`
      sweep, that one duplicate `.srcs` has to be removed by hand before the
      move; nothing in this API removes a history, by design.

    Both procedures are spelled out in docs/SPEC.md section 9.8, which also
    records what the second one costs.
    """

    path: str
    version: str
    author: str
    date: str
    verdict: ExternalChangeVerdict
    moved_to: str | None
    reason: str


@dataclass(eq=False)
class ExternalChangeReport:
    """What `external_changes()` found: history whose page is gone.

    ADVISORY, in the same sense `OrphanReport` is and for a sharper reason --
    this one is read as "here is what someone did behind the wiki's back", and
    every verdict on it is inferred from content rather than observed.

    `scanned` counts history entries examined. `complete` is carried rather
    than derived, for the reason `OrphanReport` gives at length: `ReconcileReport`
    left `in_sync` to be recomputed by callers and two of them duly did.

    `unscanned` names what this call could not examine, and both kinds matter
    in the dangerous direction:

    - a LIVE PAGE whose content could not be read cannot be matched, so a
      history that really was a rename OF that page is reported as a delete;
    - a HISTORY that could not be read produces no entry at all, so a page
      that really did vanish is not reported at all. That one is the worse
      shape -- silence reading as "nothing happened" -- and it is exactly
      why a bad history lands here instead of only in the log.

    A verdict, and the absence of one, are both only as good as `complete`.

    `external_changes()` itself is NOT on `WikiStorage`, matching its closest
    sibling `orphaned_assets()` and for the same reason: a backend that keeps
    pages somewhere other than a filesystem has no history mirror to have
    orphans in, and both consumers 501 rather than call it. An ABC default
    returning an empty report would be unreachable code whose only effect
    would be to make "nothing happened" a possible answer to a question that
    was never asked. Contrast `unresolved_assets()`, whose `[]` default IS
    reached, because that one is called through the interface.

    Deliberately NOT part of `ReconcileReport`. That type's `in_sync` is
    computed by subtraction in `routers/wiki.py` and `mcp_server.py` both, and
    a test pins its response dict by exact equality -- SPEC section 4.10 step 5
    recorded that trap after hitting it, and adding to `scanned` there would
    make two consumers silently wrong. The sweep that CAPTURES and the report
    that INSPECTS are also different operations: this one writes nothing.
    """

    changes: list[ExternalChange]
    scanned: int
    unscanned: list[str]
    complete: bool


@dataclass(frozen=True)
class AmbiguousTarget:
    """A wikilink spelling that names more than one page.

    The condition under which `markup.resolve_target_path()` stops resolving
    and starts CHOOSING. Links here are not broken -- they resolve, every
    time, to `resolves_to` -- and that is the problem: the winner is whichever
    path sorts first, so alphabetical accident decides what a link means. It
    is GPC-185's open tie-break (docs/SPEC.md §8), and this type exists so the
    decision can be made about real files rather than hypothetical ones.

    `kind` says WHICH tie-break, because there are two and they are reached
    differently:

    - `"filename"` -- `target` is the spelling as resolution sees it, carrying
      `.md`, since that is what `normalize_wikilink_target()` turns `[[Foo]]`
      into. Writing either form reaches the same entry. A full path is also a
      key in that index and an exact match beats a suffix match, so
      `[[notes/Foo]]` names `notes/Foo.md` outright even while
      `a/notes/Foo.md` also ends that way -- and that spelling is left off
      this list. But it only settles things while there is ONE exact match:
      an NFC and an NFD spelling of one name are two files that both match
      the same key, resolution returns whichever comes first in index order,
      and that IS a tie being broken.
    - `"alias"` -- `target` is a frontmatter `aliases:` entry, declared by
      more than one page. No `.md`, because an alias is a NAME rather than a
      filename (`build_alias_index`). Reached only for a target filename
      resolution already failed on, which makes it rarer, not milder: the
      same `min()` decides it and nothing else in the app would say so.

    Missing the alias half is how this report was first written, and it made
    its one claim -- "here is what the tie-break decides" -- false for one of
    the two places the tie-break lives.
    """

    target: str
    kind: AmbiguousTargetKind
    candidates: list[str]
    resolves_to: str


@dataclass(eq=False)
class AmbiguousTargetReport:
    """Every link spelling in the vault that the tie-break decides.

    An empty list is the meaningful, expected answer: measured on this wiki on
    2026-08-25, 111 pages produced 111 unique basenames, no ambiguous index
    key, and no alias declared twice -- so NEITHER `min()` has actually run. That is exactly why this report
    is worth having BEFORE the first collision -- a convention settled while
    nothing is at stake is a decision, and settled afterwards it is a
    migration (the reasoning §4.10 used to fix the attachment conventions
    while the vault still held zero attachments).

    No `complete`/`unscanned`, unlike its neighbours, and the two halves reach
    that differently. The filename half reads the path listing only, which
    either answers in full or raises. The alias half goes through
    `alias_index()`, which SKIPS a page it cannot read rather than failing the
    whole index -- a deliberate choice there, and one this report inherits: a
    collision involving an unreadable page is invisible here. Stated rather
    than papered over with a flag this cannot compute, since `alias_index()`
    does not report which pages it skipped.

    ATTACHMENTS ARE NOT INCLUDED, and that is a decision. Their side of the
    same index refuses to choose (§4.10 D4) rather than picking one, so an
    ambiguous attachment fails visibly at the point of use -- `check_links`
    reports it and, since 2026-08-25, the page shows a notice for recordings.
    Listing both here would make this report's one claim -- "something is
    being decided for you silently" -- false for half its entries.

    `eq=False` for the same underlying reason `LinkGraph` gives -- list
    fields, so generated value semantics buy this nothing -- but NOT the
    trap that docstring describes: that one needs `frozen=True` to generate
    the `__hash__` that looks usable and isn't, and this class (like
    `ExternalChangeReport`, the module's other non-frozen report) is not
    frozen, so the default `eq=True` would simply have set `__hash__ = None`
    instead. Here `eq=False` keeps the inherited identity `__eq__`/`__hash__`
    (found auditing this in round 47; the reason was cited, not the
    decorator).
    """

    targets: list[AmbiguousTarget]
    pages: int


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
        require_precondition: bool = False,
    ) -> PageContent:
        """Creates or updates a page.

        Content that reached the live page WITHOUT going through this
        interface -- a page edited straight in an editor/Obsidian, synced
        in via Dropbox/JuiceFS, restored by an importer or `git checkout`;
        all supported workflows for a storage whose live copy is a plain
        file -- must be committed as a version of ITS OWN before this
        write is applied, whenever it differs from what history records as
        current. Implementations must attribute that capture commit to
        something OTHER than this call's `author`: the caller did not make
        that edit, and folding it into their commit is precisely what
        makes a page's history stop describing what happened to it (the
        resulting single commit's diff contains both edits mixed together,
        and the intermediate state is recoverable from nowhere). The same
        requirement applies to `delete_page` below, more urgently -- it
        unlinks the live file, so an uncaptured out-of-band edit is not
        merely misattributed but destroyed.

        This capture is best-effort in exactly one direction: content that
        cannot be read as text (a non-UTF-8 live file) may be skipped, but
        content that merely could not be read right now (an I/O or
        permission error) must abort the call rather than proceed to
        overwrite it.

        A write whose `content` already matches the page's current version
        creates NO new version -- the returned `PageContent` reports the
        existing version, author, date and message unchanged, and the
        page's history is left exactly as it was. Implementations must
        compare through whatever normalization they apply on the way to
        storage (`LocalFileStorage` commits through SimpleRCS, which
        appends a trailing newline to non-empty text, so `"a"` and `"a\\n"`
        are the same write), and must still write the live page content:
        the live copy and the stored version can legitimately be out of
        sync (a page edited directly on disk), and a caller that gets a
        success back must be able to read that exact content straight
        after. Preconditions are evaluated FIRST and independently -- a
        no-op write carrying an unsatisfiable `if_match`/`if_none_match`
        is still rejected with `PageConflictError`, since those are about
        the version the caller believed it was writing against, not about
        whether the bytes turned out to differ.

        `require_precondition`: when true, a write that would OVERWRITE an
        existing page and carries neither `if_match` nor `if_none_match` is
        rejected with `PreconditionRequiredError` (RFC 6585's 428) instead
        of silently discarding whatever was there. Creating a page that
        doesn't exist is unaffected -- there is no prior content to lose,
        and requiring a precondition there would break bulk import for a
        conflict that cannot happen. Implementations must evaluate this
        against the same atomic, under-the-lock existence check their own
        precondition logic uses, not a separate call a caller could race.

        Defaults to `False` so this interface stays a mechanism rather than
        a policy: whether unconditional overwrites are allowed is a
        deployment decision, and it is made once, at the HTTP layer
        (`Settings.require_write_preconditions`), where the clients that
        would be affected actually live.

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
    def delete_page(
        self,
        path: str,
        *,
        author: str,
        if_match: str | None = None,
        require_precondition: bool = False,
    ) -> None:
        """Removes the live page.

        Its `.srcs` history is intentionally kept (with a tombstone commit)
        so `get_history()` still reflects the deletion — see GPC-188 notes.
        If the page had no history yet at all (its file existed on disk but
        was never written through `write_page` -- see `LocalFileStorage`'s
        module docstring on files placed directly under the storage root),
        implementations should seed one real version with the page's
        current content before the tombstone, so this guarantee holds even
        then rather than leaving a "deleted" entry with nothing behind it.

        TWO SUCCESS SHAPES, and the second one is why this is spelled out
        (round 56). The ordinary one removes a live file and tombstones its
        history. The second takes a path that has a history but NO live file
        -- history someone orphaned by deleting or renaming the file outside
        the wiki, which is exactly what `external_changes()` reports -- and
        records the tombstone alone, touching no file at all. Without it the
        report named a fix that did not exist: implementations raised
        `PageNotFoundError` for precisely the paths the report listed, so
        an entry once raised could never be cleared, and on a deployment
        whose only human-facing rename and delete surface is a file manager
        that is every entry.

        Still `PageNotFoundError`, in both shapes: a path with no history at
        all, a history with a valid file but zero commits, and a history
        whose HEAD is ALREADY a tombstone. The last one is not politeness
        about a redundant call -- a second `[deleted]` stamped over a
        `[moved to <dest>]` would erase the only record of where that page
        went.

        Implementations must not create the live file, or resurrect one that
        reappeared mid-call, to satisfy the second shape. A file that comes
        back during the call (an editor's undo, a sync client reverting the
        delete upstream) means the caller's premise is gone, and the honest
        answer is to refuse rather than to delete something nobody read.

        `require_precondition`: as on `write_page` -- when true, deleting a
        page that exists without an `if_match` is rejected with
        `PreconditionRequiredError`. No `if_none_match` counterpart: "delete
        only if absent" is not an operation.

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
    def move_page(
        self,
        path: str,
        new_path: str,
        *,
        author: str,
        if_match: str | None = None,
        rewrite_links: bool = False,
    ) -> MoveResult:
        """Renames or moves a page, carrying its history with it.

        A page's history belongs to the PAGE, not to the path it happens to
        sit at, so the whole `.srcs` moves and the page's version numbering
        continues uninterrupted at its new name. Without this operation a
        rename means starting over from version 1 with the old history
        orphaned at a path nothing points to -- and renaming is not an
        exotic act on a wiki whose pages are files in a folder people tidy.

        The old path keeps a tombstone: one commit whose log is
        `[moved to <new path>]`, mirroring `delete_page`'s `[deleted]`
        convention. `GET` on the old path still reports the page as gone
        (there is no live file), but "where did it go" now has an answer
        for anyone arriving from an old link or bookmark, and nothing about
        the page's past is silently unreachable.

        Out-of-band content at the source is captured first, exactly as
        `write_page` does (see its contract) -- an edit made in an editor
        and not yet recorded must not be lost to a rename.

        Refuses rather than overwrites when the destination already exists,
        including when it exists only as history (a soft-deleted page):
        moving onto it would destroy that page's past to make room, which
        is the one thing this storage does not do.

        `if_match`, when given, applies to the SOURCE page's current
        version, so a caller can decline to move a page that changed since
        they looked at it.

        `rewrite_links` is off by default. When off, implementations report
        the pages that linked to the old name and change nothing else --
        those links are now red, and this reports it rather than deciding
        for the author. When on, implementations rewrite them, each as its
        own ordinary commit attributed to `author`, and report which ones
        actually changed. Rewriting must not be all-or-nothing across
        pages: the move has already happened by then, and a failure to
        rewrite one page is not a reason to leave the rest pointing at a
        name that no longer exists.
        """
        ...

    @abstractmethod
    def reconcile(self) -> ReconcileReport:
        """Captures every out-of-band edit in the wiki, in one sweep.

        `write_page`/`delete_page` capture the page they are about to
        touch (see `write_page`'s own contract), which means an edit made
        outside this interface becomes a version only when someone next
        writes that page. Until then it is readable but absent from
        `get_history()`/`get_recent_changes()` -- for a storage whose live
        copy is a plain file that anyone may edit, "eventually, if someone
        happens to save this page again" is not a guarantee. This method
        is what closes that: it applies the same capture rule to every
        page, on demand.

        Implementations must reuse their own `write_page` capture logic
        rather than reimplementing the rule, must take the same per-page
        lock a write does (a sweep runs concurrently with live traffic),
        and must be idempotent -- a second sweep over an unchanged wiki
        captures nothing.

        One page's failure must NOT abort the sweep: report it in
        `ReconcileReport.failed` and continue. A page that cannot be
        captured is exactly a page still at risk, so stopping early would
        leave the rest of the wiki in that state too.
        """
        ...

    def search(self, query: str, limit: int = 20, context_lines: int = 5) -> list[SearchHit]:
        """Pages whose path or body contains `query`, case-insensitively.

        Substring matching over a full scan -- no index, no ranking, no
        stemming. That is docs/SPEC.md §3's own explicit call ("제목/파일명
        매칭 + 필요하면 grep 정도로 충분", with SQLite FTS/Elasticsearch
        named as a later step), and this is the "grep" half of it made
        reachable instead of left to the operator's shell.

        Concrete, not abstract, for the same reason `alias_index()` below
        is: it's derivable from `list_page_paths()` + `read_page()`, so a
        new backend gets search for free rather than reimplementing it.
        A backend that can do better (a real index, a database `LIKE`)
        overrides it.

        `limit` bounds the number of PAGES returned and `context_lines` the
        matching lines kept per page -- both because the largest consumer
        of this is an AI agent deciding what to open next, and an unbounded
        answer to a two-letter query is a whole-corpus dump into its
        context. Scanning stops as soon as `limit` hits, so a broad query
        is also cheap, not just small.

        An unreadable page is reported (if its path matched) rather than
        failing the whole search: a wiki-wide scan will eventually meet
        one, and a searcher left with nothing is worse off than one served
        the other 106 pages. Same reasoning -- and, since round 47, the same
        `PAGE_LEVEL_READ_ERRORS` tuple -- as `alias_index()`'s own skip.

        "Case-insensitively" is `_folded()` (top of this module): NFC
        composition folded as well as case, since round 51. Unicode gives one
        visible name several byte spellings -- precomposed "회의록" versus the same syllables
        decomposed into Jamo -- and the deployment target (ext4, and this
        project's own container) stores them as distinct bytes. Every other
        matching surface in this codebase already folds composition, each
        one an explicit audit fix: `extract_tags` (round 20),
        `resolve_target_path`/`build_target_index`, `_strip_block_id` (round
        22), `unresolved_links` (round 47), `ambiguous_targets`,
        `external_changes`, `asset_candidates`. Search was the leftover, and
        the gap showed exactly where it hurts most: a page a `[[wikilink]]`
        opens perfectly was unfindable by the very name printed on it -- a
        reader concludes it does not exist, and an agent calling
        `search_wiki` before writing creates a duplicate.
        """
        needle = _folded(query)
        if not needle.strip():
            # An empty query matches every line of every page -- not a
            # useful answer to any question, and the one shape most likely
            # to arrive by accident (an empty search box, an agent passing
            # through a blank variable).
            return []
        hits: list[SearchHit] = []
        for path in self.list_page_paths():
            if len(hits) >= limit:
                break
            title_hit = needle in _folded(path)
            try:
                content = self.read_page(path).content
            except PAGE_LEVEL_READ_ERRORS:
                # `PAGE_LEVEL_READ_ERRORS`, not the `WikiStorageError` base
                # this used to catch (found auditing this in round 47). That
                # base also covers `StorageMisconfiguredError`, so a
                # deployment that broke AFTER this scan took its
                # `list_page_paths()` snapshot -- `<root>/.srcs` replaced by a
                # file, the root unmounted -- was answered with a normal 200
                # and `truncated: false`, i.e. "here is the whole wiki", on
                # storage every single-page route correctly 500s for. That is
                # exactly the distinction `PAGE_LEVEL_READ_ERRORS` was named
                # to draw; see its own comment in `exceptions.py`.
                if title_hit:
                    hits.append(SearchHit(path=path, lines=(), unreadable=True))
                continue
            # Matched on the folded line, but the ORIGINAL line is what
            # goes into the hit -- a reader must be shown the bytes the page
            # actually holds, not a normalized rewrite of them.
            matching = tuple(line.strip() for line in content.splitlines() if needle in _folded(line))
            if matching or title_hit:
                hits.append(SearchHit(path=path, lines=matching[:context_lines]))
        return hits

    def unresolved_links(self, content: str, path: str = "") -> list[str]:
        """The `[[wikilinks]]` in `content` that resolve to no real page.

        A dry run for content that has not been written yet -- which is why
        it takes `content` rather than a path. Writing is not blocked on it:
        a page full of red links is a valid document and sometimes a
        deliberate one (links to pages about to be written next), so this
        reports rather than rejects. What it prevents is the failure this
        wiki has actually had -- the linkBrain import turned 550 links red
        in one pass, and nothing at the HTTP layer noticed, because at that
        layer the document was perfectly valid.

        `path` is the page the content is destined for, so a self-link
        resolves. Pass it when editing an existing page; omit it for a
        draft that has no home yet.

        Targets are returned normalized (`markup.normalize_wikilink_target`)
        and deduplicated, so `[[Ghost]]` and `[[Ghost.md]]` report as the
        one missing page they actually are, matching what the graph view's
        `unresolved` already does. Same-document anchors (`[[#Heading]]`)
        are skipped -- they name no target page, so calling them broken
        would flag every page that cites its own sections, which is most of
        them.
        """
        known = self.list_page_paths()
        if path and path not in known:
            known = [*known, path]
        index = markup.build_target_index(known)
        alias_index = self.alias_index()
        unresolved: list[str] = []
        seen: set[str] = set()
        for link in markup.extract_wikilinks(content):
            if not link.target or markup.is_asset_embed(link):
                # `![[diagram.png]]` names an attachment, not a page --
                # `render.py` turns it into an `<img>`, so calling it a
                # broken link would report every image in the wiki as one
                # and teach authors to "fix" markup that was already
                # correct. See `markup.is_asset_embed`.
                continue
            if markup.resolve_target_path(link.target, index, alias_index) is None:
                # `unicodedata.normalize("NFC", ...)` FIRST, then
                # `normalize_wikilink_target()` (which only ever appends or
                # case-fixes a trailing ".md" -- it never touches Unicode
                # composition). `resolve_target_path()` already NFC-normalizes
                # internally when deciding whether something resolves, so only
                # this *unresolved* branch was left comparing raw spellings:
                # two links to the same not-yet-created page typed in
                # different (but visually identical) compositions -- NFC vs
                # NFD, the ordinary case for this wiki's own Korean content
                # depending on which IME/editor produced them -- deduped to
                # two entries for what a reader sees as one missing page,
                # while `get_link_graph()` (round 20) and `unresolved_assets()`
                # both already collapsed them to one. Both halves ship in the
                # same POST /check-links response, so the two fields
                # disagreed about the same content (found auditing this in
                # round 47).
                normalized = markup.normalize_wikilink_target(unicodedata.normalize("NFC", link.target))
                if normalized not in seen:
                    seen.add(normalized)
                    unresolved.append(normalized)
        return unresolved

    def unresolved_assets(self, content: str) -> list[str]:
        """The attachment embeds in `content` -- `![[diagram.png]]` -- that name no real file.

        The other half of `unresolved_links()`, and deliberately a SEPARATE
        list rather than more entries in that one. A missing attachment is
        not a missing page: reporting `diagram.png` among the unresolved
        wikilinks would send it through `normalize_wikilink_target()` and
        surface it as `diagram.png.md`, telling the author to create a page
        that should never exist. That misreport is the specific thing
        docs/SPEC.md section 4.8 removed, and re-introducing it in the
        opposite direction would be no better.

        Why this needs saying at all: section 4.8 closed the false-POSITIVE
        (every working image reported as a broken link) by skipping asset
        embeds entirely, which opened a false-NEGATIVE in the same motion --
        a genuinely broken `![[missing.png]]` became invisible to
        `check_links`, the graph, and backlinks alike. An attachment cannot
        even 404 loudly, since a browser draws a broken image and moves on.
        This is the surface that says so, because saying what is broken is
        the one thing `check_links` is for.

        NOT reported by the graph or by backlinks, which is a decision and
        not an omission: both are views of how PAGES relate, and a missing
        image is not a page relationship. A dashed "missing" node for an
        absent attachment would be section 4.8's ghost-node bug again,
        merely narrowed to the broken ones.

        Returns `[]` here, on the ABC, because reporting nothing is the only
        honest answer a backend that cannot enumerate attachments can give
        -- and a wrong "everything is fine" is worse than the silence this
        matches. `LocalFileStorage` overrides it. Not abstract for the same
        reason `list_asset_paths()` is not on this contract at all: a
        backend that stores pages somewhere other than a filesystem has no
        obvious answer for what an attachment is, and must not be forced to
        invent one to satisfy a page-storage interface.
        """
        return []

    def ambiguous_targets(self) -> AmbiguousTargetReport:
        """Link spellings that name more than one page, so the tie-break decides them.

        Concrete here rather than abstract or local-only: it needs nothing but
        `list_page_paths()`, which every backend already has to answer, and the
        question it asks -- "is any name in this vault no longer unique" -- is
        about the corpus, not about a filesystem. Contrast `orphaned_assets()`
        and `external_changes()`, which genuinely need files on a disk and so
        live on `LocalFileStorage` with their consumers returning 501.

        Two tie-breaks, not one. The filename half costs a
        `build_target_index()` over the listing -- the same index every page
        render already builds (§4.1's accepted O(pages) per request). The alias
        half costs a wiki-wide frontmatter read, which is why the RENDER path
        defers it behind a thunk (SPEC section 8) and why an on-demand report
        can simply pay it.

        Why this exists at all: `resolve_target_path()` settles a tie with
        `min()`, which is deterministic and arbitrary -- the path that sorts
        first wins, so alphabetical accident decides what a link means. That is
        GPC-185's open tie-break, deferred until a hierarchy convention exists
        (docs/SPEC.md §8). Deferring it is only safe while nothing collides,
        and nothing here was telling anyone when that stopped being true.
        """
        paths = self.list_page_paths()
        index = markup.build_target_index(paths)
        targets = []
        for key, candidates in index.items():
            if len(candidates) <= 1:
                continue
            # An exact full-path match wins outright -- but only settles
            # anything while there is ONE of them. Two paths can both match a
            # key exactly and still be different files: NFC and NFD spellings
            # of one name coexist on a composition-preserving filesystem, which
            # is this app's deployment target, and `orphaned_assets()` already
            # keeps a LIST per normalized form for exactly that reason.
            # `resolve_target_path()` then returns the FIRST exact match in
            # index order -- deterministic, arbitrary, and not even `min()`.
            exact = [c for c in candidates if unicodedata.normalize("NFC", c) == key]
            if len(exact) == 1:
                continue
            tied = exact or candidates
            targets.append(
                AmbiguousTarget(
                    target=key,
                    kind="filename",
                    candidates=sorted(tied),
                    # Mirrors resolution rather than restating it: an exact
                    # match wins by position, everything else by `min()`.
                    resolves_to=exact[0] if exact else min(candidates),
                )
            )
        # The OTHER `min()` in `resolve_target_path()`. Two pages may declare
        # the same alias -- `build_alias_index` says so in as many words --
        # and the same arbitrary winner is picked. Costs a wiki-wide
        # frontmatter read, which this surface can afford (`orphaned_assets()`
        # and `get_link_graph()` already do) even though the render path
        # deliberately cannot, which is why that one defers it (SPEC section 8).
        targets += [
            AmbiguousTarget(target=alias, kind="alias", candidates=sorted(candidates), resolves_to=min(candidates))
            for alias, candidates in self.alias_index()().items()
            if len(candidates) > 1
        ]
        return AmbiguousTargetReport(targets=sorted(targets, key=lambda t: (t.kind, t.target)), pages=len(paths))

    def alias_index(self) -> Callable[[], dict[str, list[str]]]:
        """A deferred, memoized `alias -> paths` index over the whole wiki.

        The frontmatter-`aliases:` fallback for wikilink resolution
        (docs/SPEC.md §8): Obsidian opens `[[System Overview]]` on a page
        whose file is `System-Overview.md` when that page declares the
        alias, and without this the same link renders as a red
        "not created yet" link on the web -- the one place the two
        deliberately diverged.

        Concrete, not abstract: it's derivable from `list_page_paths()` +
        `read_page()`, which every implementation already has to provide,
        so a new backend gets alias resolution for free rather than having
        to reimplement it. `LocalFileStorage` overrides nothing here --
        its own `get_backlinks`/`get_link_graph` instead build the index
        from content they have ALREADY read (see `_alias_index_thunk`
        there), which is strictly cheaper than this generic path and the
        reason this one is only ever reached from the routers.

        Returns a thunk rather than the index because building it means
        reading every page, and the callers that want it (page render, the
        `links` field of `GET /pages/{path}`) resolve almost everything by
        filename first -- see `markup.AliasIndex`. Call it at most once per
        request and pass it down; it memoizes -- a raised deployment-level
        failure included, not just a successful build (round 46, see
        `_index`/`_error` in the `build()` closure below) -- so repeated
        calls within one request are free.

        A page-level failure to read one page (`PAGE_LEVEL_READ_ERRORS`) is
        skipped rather than failing the whole index: it stays a perfectly
        good resolution target by filename, and one unreadable page
        shouldn't turn every alias in the wiki into a red link. A
        DEPLOYMENT-level failure is different and deliberately NOT skipped
        -- matching `_embed_source_for_scan`'s identical distinction -- so
        it propagates and fails the whole build; see `_index`/`_error` for
        why that failure is then remembered rather than retried. Unlike
        `get_link_graph()`, this has no aggregate byte budget -- at POC
        scale (~100 pages) it doesn't need one, and adding a second budget
        mechanism before anything has hit the first is exactly the
        speculative work docs/SPEC.md §4.1 argues against.
        """

        # A bare `@functools.cache` memoizes only a NORMAL return, never a
        # raised exception (round 46). The loop below still deliberately lets
        # a deployment-level failure PROPAGATE -- that part is unchanged, and
        # intentional, matching `_embed_source_for_scan`'s identical choice --
        # but before this fix, nothing then remembered that it had happened:
        # `orphaned_assets()` shares ONE thunk across every page in the scan,
        # so once a broken deployment raised here, every LATER page needing
        # alias fallback re-ran this same `list_page_paths()` + `read_page()`
        # walk from scratch, hit the identical failure, and raised again --
        # turning one O(pages) walk into as many repeats as the scan has
        # pages needing alias resolution, silently absorbed by
        # `_render_for_scan`'s own broad except each time. `_index`/`_error`
        # hold whichever happens FIRST -- the built index, or the exception
        # that stopped it -- so every call after the first genuinely costs
        # nothing, matching this method's own docstring above.
        _index: dict[str, list[str]] | None = None
        _error: Exception | None = None

        def build() -> dict[str, list[str]]:
            nonlocal _index, _error
            if _error is not None:
                # The SAME exception instance, deliberately, not a fresh copy
                # -- but reset to a blank traceback right before every raise
                # (round 46, found empirically): Python extends an exception
                # object's OWN `__traceback__` chain by one frame on every
                # `raise`, whether or not it is the same `raise` statement
                # that first created it. Re-raising `_error` as-is on each of
                # N later calls therefore grows a single shared traceback
                # without bound (measured: 5 replays through one wrapper
                # frame reached 11 accumulated frames), which both bloats
                # `_render_for_scan`'s `logger.exception()` output and keeps
                # every earlier call's stack frames -- including the partial
                # `pages` list below -- alive for the traceback's whole
                # lifetime. `.with_traceback(None)` clears that chain first,
                # so each replay's traceback is bounded to its OWN call depth
                # rather than accumulating every replay before it. A fresh
                # exception INSTANCE was deliberately not built instead:
                # several `WikiStorageError` subclasses take constructor
                # arguments that don't round-trip through `.args`
                # (`StorageMisconfiguredError` takes none at all), so
                # reconstructing one generically is not safe to do here.
                # This mutates the SAME shared instance every replay, so a
                # caller that catches it and holds the reference across this
                # thunk's NEXT call (unlike today's only caller, which logs
                # and discards synchronously) would see its `__traceback__`
                # truncated out from under it. Not a concern today; would be
                # if a future caller ever collected several of these to
                # summarize at the end of a scan.
                raise _error.with_traceback(None)
            if _index is not None:
                return _index
            pages = []
            try:
                for path in self.list_page_paths():
                    try:
                        pages.append((path, self.read_page(path).content))
                    except PAGE_LEVEL_READ_ERRORS:
                        # Page-level only, matching `_embed_source_for_scan`.
                        # Swallowing a deployment-level failure here silently drops
                        # that page's aliases, so a link written in alias form stops
                        # resolving -- and the orphan scan now RENDERS with this
                        # index, so an attachment reached only through an aliased
                        # transclusion would be reported deletable with
                        # `complete: true`. A partial answer that cannot be told
                        # apart from a correct one is the failure that whole report
                        # is built to avoid.
                        continue
                _index = markup.build_alias_index(pages)
            except Exception as exc:  # noqa: BLE001 -- cached and re-raised as-is, never swallowed
                _error = exc
                raise
            return _index

        return build

    @abstractmethod
    def get_link_graph(self) -> LinkGraph:
        """Wiki-wide graph of every page-to-page [[wikilink]] — see
        `LinkGraph`'s docstring. Not part of the original 4-screen scope
        (docs/SPEC.md §5.3); added as a graph view alongside it."""
        ...
