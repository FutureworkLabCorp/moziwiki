"""Wiki-wide JSON endpoints that don't belong under `/pages/{path}`."""

import html
from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query

from moziwiki import markup, render, titles
from moziwiki.config import Settings, get_settings
from moziwiki.dependencies import get_storage
from moziwiki.plugins import Wiki, load
from moziwiki.render_inputs import MAX_EMBED_EXPANSIONS, asset_paths, embed_source
from moziwiki.schemas import (
    AmbiguousTargetRead,
    AmbiguousTargetsRead,
    CheckLinksRead,
    CheckLinksRequest,
    ErrorDetail,
    ExternalChangeRead,
    ExternalChangesRead,
    GraphEdgeRead,
    GraphRead,
    OrphanAssetsRead,
    PageSectionsRead,
    PageSummary,
    PreviewRead,
    PreviewRequest,
    ReconcileFailureRead,
    ReconcileRead,
    SearchHitRead,
    SearchRead,
    SectionRead,
    TitleRead,
)
from moziwiki.storage.base import WikiStorage
from moziwiki.storage.exceptions import PAGE_LEVEL_READ_ERRORS
from moziwiki.storage.local import LocalFileStorage

# `responses={422: {"model": ErrorDetail}}` -- same fix and reasoning as
# routers/pages.py's/routers/assets.py's identical router-level override
# (round 23) -- found auditing this in round 24: this router's own
# `GET /recent-changes` route has a real validated query parameter
# (`limit`, below) that can and does trigger a genuine 422 with this
# corrected shape at runtime, but this router never got the fix applied to
# its two siblings. See ErrorDetail's own docstring (schemas.py).
router = APIRouter(tags=["wiki"], responses={422: {"model": ErrorDetail}})


@router.get("/recent-changes")
def recent_changes(
    storage: Annotated[WikiStorage, Depends(get_storage)],
    # ge=1: mirrors routers/pages.py's get_history `limit` param -- see that
    # route's comment for why a bare `int | None` is wrong here too.
    # get_recent_changes() -> LocalFileStorage.get_recent_changes() does
    # `changes[:limit]`, plain Python slice semantics: limit=0 silently
    # means "empty list" (not "unlimited", which `[:0]` doesn't spell) and a
    # negative limit silently means "all but the last |limit| entries"
    # (`[:-1]` drops the oldest) -- neither is a value a caller could
    # sensibly mean, so reject them with a normal 422 instead of passing
    # them through (found auditing this: the sibling /history endpoint was
    # already fixed for the exact same class of surprise, this one wasn't).
    #
    # `int`, not `int | None` -- found auditing this in round 44. Unlike
    # `/pages/{path}/history`'s OWN `limit` (default `None`, where
    # omitting the query param genuinely reaches `None` -- see that
    # route's own comment -- and the storage layer treats `None` as a
    # real, meaningful "unlimited" value), THIS endpoint's own default is
    # `50`, not `None` -- there is no way for a client to ever actually
    # reach `None` here (omitting the param uses the `50` default;
    # explicitly sending an empty/null value is REJECTED with a 422 by
    # `Query(ge=1)`, confirmed directly: `GET /recent-changes?limit=`
    # returns 422 "unable to parse string as an integer", not a
    # successful request with `limit=None`). The pre-fix `int | None`
    # annotation nonetheless made FastAPI's generated OpenAPI schema
    # declare `limit` as `anyOf: [{type: integer, minimum: 1}, {type:
    # null}]` -- actively WRONG, not just imprecise, about which values
    # are genuinely reachable: a codegen consumer (openapi-generator,
    # orval, etc.) following the spec could reasonably construct a
    # request passing `limit=null` expecting it to succeed (mirroring
    # the sibling /history endpoint's own real, correct nullable
    # behavior) and get an unexpected 422 instead.
    limit: Annotated[int, Query(ge=1)] = 50,
) -> list[PageSummary]:
    """§4.3: `list_pages()` sorted by date — no separate activity log."""
    return [PageSummary(**asdict(page)) for page in storage.get_recent_changes(limit=limit)]


@router.get("/graph")
def link_graph(storage: Annotated[WikiStorage, Depends(get_storage)]) -> GraphRead:
    graph = storage.get_link_graph()
    return GraphRead(
        nodes=graph.nodes,
        unresolved=graph.unresolved,
        edges=[GraphEdgeRead(**asdict(edge)) for edge in graph.edges],
        page_tags=graph.page_tags,
    )


@router.get("/search")
def search(
    storage: Annotated[WikiStorage, Depends(get_storage)],
    # `min_length=1` -- an empty query matches every line of every page,
    # which is not a useful answer to any question and is the shape most
    # likely to arrive by accident (an empty search box submitted, a client
    # passing through a blank variable). `storage.search()` itself answers
    # `[]` to one rather than raising, which is the right contract for a
    # library call; turning it into a 422 is this layer's job.
    q: Annotated[str, Query(min_length=1, description="Substring to look for, case-insensitive.")],
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
) -> SearchRead:
    """§3: full-text search, done as a scan -- no index, no ranking.

    docs/SPEC.md scoped this out of the POC as "제목/파일명 매칭 + 필요하면
    grep 정도로 충분", naming SQLite FTS/Elasticsearch as the later step.
    This is the grep half made reachable rather than left to the operator's
    shell -- same cost model as `/graph` and `/recent-changes` (O(pages) per
    request, §4.1), and it stops at `limit` so a broad query is cheap too.
    """
    hits = storage.search(q, limit=limit)
    return SearchRead(
        query=q,
        hits=[SearchHitRead(path=h.path, lines=list(h.lines), unreadable=h.unreadable) for h in hits],
        truncated=len(hits) >= limit,
    )


@router.get("/titles")
def find_titles(
    storage: Annotated[WikiStorage, Depends(get_storage)],
    q: Annotated[str, Query(description="Words in a page's name. Hangul initials (ㅎㅇㄹ) are enough.")],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[TitleRead]:
    """Pages by name, the closest first. Opens no page, so the header's search asks while one types."""
    found = titles.find(storage.list_page_paths(), q, limit)
    return [TitleRead(name=markup.page_name(path), url=markup.page_url(path)) for path in found]


@router.get("/sections")
def sections(storage: Annotated[WikiStorage, Depends(get_storage)]) -> list[PageSectionsRead]:
    """Every page's sections, for the finder above the page list.

    Parses every page (269 pages of 10 MB: 1.8 s), so the browser asks once, when
    the reader turns to the finder, and not with each screen.
    """
    found = []
    for path in storage.list_page_paths():
        try:
            body = markup.split_frontmatter(storage.read_page(path).content)[1]
        except PAGE_LEVEL_READ_ERRORS:
            body = ""  # the page can still be found by its name
        items = render.toc_items(render.render_headings_html(body))
        read = [SectionRead(id=html.unescape(item["id"]), text=html.unescape(item["text"])) for item in items]
        found.append(PageSectionsRead(path=path, url=markup.page_url(path), sections=read))
    return found


@router.post("/check-links")
def check_links(
    body: CheckLinksRequest,
    storage: Annotated[WikiStorage, Depends(get_storage)],
) -> CheckLinksRead:
    """Reports which `[[wikilinks]]` in the given content resolve to nothing.

    POST, and content-in-body rather than a page path, because the point is
    to check markdown that has NOT been written yet -- the browser editor
    before saving, an agent before `PUT`. It reports; it never rejects. A
    page full of red links is a valid document and sometimes a deliberate
    one (links to pages about to be written next), so the decision stays
    with the author.

    The failure this exists for is real, not hypothetical: the linkBrain
    import turned 550 links red in a single pass and nothing at the HTTP
    layer noticed, because at that layer every one of those documents was
    perfectly valid.
    """
    unresolved = storage.unresolved_links(body.content, body.path)
    # Attachments are checked separately and reported separately -- see
    # `WikiStorage.unresolved_assets` for why they are not folded into the
    # list above. Two vault scans rather than one; both are the same O(files)
    # walk this route already pays for, on a route that runs once per save.
    unresolved_assets = storage.unresolved_assets(body.content)
    return CheckLinksRead(
        unresolved=unresolved,
        unresolved_assets=unresolved_assets,
        ok=not unresolved and not unresolved_assets,
    )


@router.post(
    "/preview",
    responses={422: {"model": ErrorDetail, "description": "The content could not be rendered."}},
)
def preview(
    body: PreviewRequest,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PreviewRead:
    """Renders markdown that has not been saved yet, for the browser editor's
    live preview pane.

    POST, and content-in-body rather than a page path, for the same reason
    `POST /check-links` above is shaped that way: the point is markdown that
    does not exist on disk. The two are the editor's pair -- one says what the
    document will LINK to, this one says what it will LOOK like.

    **It renders through the identical path `GET /wiki/{path}` does**, and
    that is the entire justification for the endpoint existing. This vault's
    markdown is `[[wikilinks]]`, `![[transclusion]]`, callouts, block refs,
    `#tags`, mermaid and Office embeds; a client-side markdown library knows
    none of it, so an editor previewing with its own renderer would show the
    author a document that is not the one they are about to save -- silently,
    and most confidently on exactly the syntax that makes this a wiki. Every
    input the page view gathers, this gathers the same way and from the same
    helpers (`render_inputs`), including the transclusion budget: rendering
    unsaved content is the ONLY difference between the two calls.

    `path` is not required and not read from any route parameter, because a
    draft may have no page yet. Given one, it does the same work it does for
    `check-links`: `known_paths` is what a `[[link]]` resolves against, and
    the page being edited is in that list already if it exists -- what the
    path adds is that a same-note `![[#Heading]]` slices out of THIS body,
    which `render_page_html` handles by seeding the embed context with it.

    The response is HTML, and the caller injects it. That is safe for the one
    reason `view_page.html` may render `content_html` unescaped: it is this
    server's own output from a renderer built with `escape=True`, so raw HTML
    typed into the editor comes back as escaped text rather than markup. See
    `PreviewRead.html`.
    """
    _meta, body_md = markup.split_frontmatter(body.content)
    try:
        html = render.render_page_html(
            body_md,
            storage.list_page_paths(),
            embed=render.embed_context(
                embed_source(storage), MAX_EMBED_EXPANSIONS, Wiki(storage, body.path, load(settings.plugin_dir))
            ),
            alias_index=storage.alias_index(),
            asset_paths=asset_paths(storage),
        )
    except render.EmbedExpansionsExhausted:
        # 422 and the same sentence the page view answers with, deliberately:
        # this is the one error where the preview's job is to tell the author
        # something BEFORE they hit Save, and telling them in different words
        # than the page will use afterwards would read as two problems.
        #
        # Not a partial render. Whatever the page view refuses to show a
        # reader, the preview must refuse to show the author -- a preview that
        # succeeds on a document the page view then rejects is the failure
        # mode this whole endpoint exists to rule out.
        raise HTTPException(
            status_code=422,
            detail=(
                f"This page expands more than {MAX_EMBED_EXPANSIONS} transclusions "
                "(`![[...]]` embeds, counted through every level of nesting) and was not rendered. "
                "Reduce the number of embeds, or the number of embeds on the pages it embeds."
            ),
        ) from None
    # The same three markers `view_page` reads off its own rendered HTML, for
    # the same reason and with the same forgery argument: each is an exact
    # opening tag this renderer emits, and `escape=True` escapes the `"` on
    # every text-bearing path, so no page content can spell one. Reported
    # rather than acted on -- this route sends no assets, and a caller that
    # already has mermaid loaded must not be told to load it twice.
    return PreviewRead(
        html=html,
        needs_katex='class="math"' in html,
        needs_mermaid=render.MERMAID_BLOCK_MARKER in html,
        needs_office=render.OFFICE_ATTACHMENT_MARKER in html,
    )


@router.post("/reconcile")
def reconcile(storage: Annotated[WikiStorage, Depends(get_storage)]) -> ReconcileRead:
    """Captures every out-of-band edit in the wiki as a real version.

    This wiki's pages are plain `.md` files in a directory anyone can open,
    so edits routinely arrive without passing through this API -- Obsidian,
    an editor, Dropbox/JuiceFS sync, `git checkout`. `read_page()` serves
    the file itself, so such an edit is visible immediately; what it is not
    is a version. `PUT /pages/{path}` and `DELETE` capture the one page
    they touch, which means an edit to a page nobody writes again stays
    absent from `/recent-changes` and the page's history indefinitely. This
    sweep is what closes that.

    POST, not GET, because it writes -- and for the same reason it is an
    explicit call rather than something `/recent-changes` does on the way
    past: a read endpoint that commits to history as a side effect is a
    surprise nobody can opt out of, including every health check and
    crawler that touches it.

    Safe to re-run: a sweep over an unchanged wiki captures nothing. It is
    also the correct thing to run after the app has been down (the edits
    made meanwhile are exactly what it exists to find), which is what
    `WIKI_RECONCILE_ON_STARTUP` automates.

    No `author` is taken. Capture commits are attributed to
    `(external edit)` -- deliberately not to whoever triggered the sweep,
    who did not make any of the edits it records.

    `in_sync` below is a SUBTRACTION, and round 52 measured what that costs.
    `reconcile()` takes one page listing up front and reports
    `scanned = len(that listing)`; a page whose live file has gone by the
    time the sweep reaches it lands in none of `captured`/`skipped`/`failed`
    (storage/local.py's `_reconcile_one` returns `None` for it, the same
    answer it gives for a page already in sync), so `scanned` minus those
    three counts it as verified. Reproduced deterministically -- three
    pages, one unlinked while the sweep was on the first -- `scanned=3,
    captured=0, skipped=0, failed=0`, so `in_sync=3`, with two pages left in
    the wiki. Storage cannot currently tell the two `None`s apart, so both
    fields are documented as the upper bounds they are (see
    `ReconcileRead`); making `in_sync` exact means `reconcile()` reporting
    the vanished pages as their own count, which is a `ReconcileReport`
    change, not an HTTP-layer one.
    """
    report = storage.reconcile()
    return ReconcileRead(
        scanned=report.scanned,
        captured=[PageSummary(**asdict(page)) for page in report.captured],
        skipped=report.skipped,
        failed=[ReconcileFailureRead(**asdict(failure)) for failure in report.failed],
        in_sync=report.scanned - len(report.captured) - len(report.skipped) - len(report.failed),
    )


@router.get("/ambiguous-targets")
def ambiguous_targets(storage: Annotated[WikiStorage, Depends(get_storage)]) -> AmbiguousTargetsRead:
    """Link spellings that name more than one page, so a tie-break decides them.

    Not a list of broken links -- the opposite. Every spelling here resolves,
    every time, to the same page. What decides which page is `min()` over the
    candidates: the path that sorts first wins, so alphabetical accident
    settles what a link means. That is GPC-185's open tie-break, deferred
    until this wiki has a hierarchy convention (docs/SPEC.md §8).

    Deferring it is only safe while nothing collides. Measured on 2026-08-25,
    111 pages had 111 unique basenames, so the tie-break had never run -- and
    nothing was going to say when that stopped being true. This is that.

    An empty list is the expected answer, and the reason to have this before
    the first collision rather than after: a convention settled while nothing
    is at stake is a decision; settled afterwards it is a migration.

    No 501 branch, unlike `orphan-assets`/`external-changes`: everything this
    needs -- the page listing and `alias_index()` -- is on the storage
    contract, so any backend can answer. It is not free, though: the alias
    half reads every page's frontmatter, which is why the RENDER path defers
    that behind a thunk and an on-demand report simply pays it.
    """
    report = storage.ambiguous_targets()
    return AmbiguousTargetsRead(
        targets=[AmbiguousTargetRead(**asdict(target)) for target in report.targets],
        pages=report.pages,
    )


@router.get("/external-changes")
def external_changes(storage: Annotated[WikiStorage, Depends(get_storage)]) -> ExternalChangesRead:
    """Pages deleted or renamed outside the wiki -- history that outlived its file.

    The gap `reconcile` cannot see. That sweep walks live pages, so a page
    removed or renamed in Obsidian is not merely uncaptured, it is unreachable
    by construction: the history it left behind has nothing pointing at it and
    no surface in this app could show it (docs/SPEC.md §9.3 G3).

    A rename is strictly worse than a delete, which is why they are told apart
    here. Deleting outside leaves one orphaned history. Renaming outside leaves
    that AND a competing chain starting over at v1.0 at the new path AND every
    backlink still naming the dead one -- so `check-links` reports a corpus
    that is perfectly intact as broken.

    READ ONLY. Nothing here is applied, and that is a decision rather than an
    unfinished edge: this same detection runs unattended behind
    `tools/vault-snapshot`, and a wrong verdict acted on there would be
    committed and snapshotted before anyone looked.

    A person who has read `reason` applies it by hand, and the two verdicts
    take different procedures:

    - `deleted` -- `DELETE /pages/{path}` with NO `If-Match`, which records a
      real tombstone on the orphaned history and removes nothing (there is no
      file left to remove). Send no precondition: the page has no live
      representation, so every `If-Match` value fails, `"*"` included, and the
      412 that comes back echoes the version it was given on both sides
      (`expected '1.1', found '1.1'` for a page reported at 1.1) -- which
      reads like a bug and is not one: the peeked version is real, and what
      fails is that no live representation exists for it to be the version
      OF. `WIKI_REQUIRE_WRITE_PRECONDITIONS` does not
      demand one here either; 428 asks for a precondition only when there is a
      live page whose content the caller might be discarding unseen.
    - `renamed` -- rename the file back to `path` OUTSIDE the wiki, the same
      way it left, and only then `POST /pages/{path}/move` to `moved_to`
      (`rewrite_links: true` to fix the backlinks the rename broke). Calling
      move on `path` as it stands 404s for the same reason: no live file. If a
      `reconcile()` sweep already captured the destination, that duplicate
      `.srcs` must be removed by hand first -- no route here deletes a
      history.

    docs/SPEC.md section 9.8 carries both procedures and what they cost.

    501 on a backend with no history mirror on a filesystem, matching
    `GET /orphan-assets`: an empty answer would read as "nothing happened".
    """
    if not isinstance(storage, LocalFileStorage):
        raise HTTPException(status_code=501, detail="External-change detection needs a filesystem history mirror")
    report = storage.external_changes()
    return ExternalChangesRead(
        changes=[ExternalChangeRead(**asdict(change)) for change in report.changes],
        scanned=report.scanned,
        unscanned=report.unscanned,
        complete=report.complete,
    )


@router.get("/orphan-assets")
def orphan_assets(storage: Annotated[WikiStorage, Depends(get_storage)]) -> OrphanAssetsRead:
    """Attachments in the vault that no page embeds.

    The counterpart to `check-links`: that one asks "does this page point at
    anything missing", this one asks "is anything here pointed at by nothing".
    A vault accumulates the second kind quietly -- an image pasted into a draft
    that was rewritten, a diagram whose page was deleted -- and until now
    nothing in the app could see them at all.

    GET and wiki-wide, unlike `check-links`, because the question is about the
    vault as it stands rather than about content that has not been written yet.

    ADVISORY, and the wording is load-bearing: this reports attachments for
    which no reference was FOUND, not attachments proven unused. Verify each
    before deleting -- attachments have no version history, so a wrong entry
    acted on cannot be undone here.

    `complete: false` means a page went unread and anything only it references
    appears here wrongly; `unscanned` names those pages. True is necessary and
    not sufficient -- see `OrphanReport` for what survives it.

    501 on a backend that cannot enumerate attachments, matching
    `GET /assets/{path}`: an orphan report with nothing to report on is not a
    meaningful empty answer, it is an unanswerable question.
    """
    if not isinstance(storage, LocalFileStorage):
        raise HTTPException(status_code=501, detail="Attachments aren't supported by the active storage backend")
    report = storage.orphaned_assets()
    return OrphanAssetsRead(**asdict(report))
