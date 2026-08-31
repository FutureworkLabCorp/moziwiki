"""The two things a route has to gather from storage before it can call
`render.render_page_html()`.

Both lived in `routers/views.py` until the editor's live preview needed
them: `POST /preview` (routers/wiki.py) renders unsaved markdown through
the identical pipeline `view_page` uses, and "identical" is the whole
point -- a preview that resolves wikilinks or attachments even slightly
differently from the page view is a preview that lies, which is exactly
the failure this project rejected an off-the-shelf editor's built-in
renderer to avoid.

They are here rather than imported across routers because the direction
matters. `routers/wiki.py` is the JSON API; `routers/views.py` is the HTML
view layer. The JSON router reaching into the view module for these would
make the API depend on the templates' module at import time for two
functions that touch neither HTTP nor Jinja -- they take a `WikiStorage`
and return a list and a callable. Nothing here knows what a response is.

Public names, unlike the `_asset_paths`/`_embed_source` they were:
they now have two callers in two modules, and a leading underscore on a
cross-module import is a claim about scope that stopped being true.
"""

from wiki_api.storage.base import WikiStorage
from wiki_api.storage.exceptions import (
    PAGE_LEVEL_READ_ERRORS,
    StorageAccessError,
    StorageMisconfiguredError,
)
from wiki_api.storage.local import LocalFileStorage

#: How many `![[Note]]` embeds ONE render will expand before the route
#: refuses to render at all. `render.MAX_EMBED_DEPTH` bounds DEPTH and
#: `_EmbedContext.stack` rules out a cycle; neither bounds BREADTH, and that
#: gap was reader-facing until round 49 -- `storage/local.py` has passed
#: `_MAX_ORPHAN_EMBED_EXPANSIONS` on the orphan-scan render since round 46,
#: and the page view, the most-hit route in the app, passed nothing.
#:
#: The shape is a fan-out, not a cycle, so nothing already here could see it:
#: A embeds B n times, B embeds C n times, C embeds D n times is n**3 distinct
#: expansions with no key ever repeating. Measured through the real app on a
#: four-file vault of 678 BYTES with n=32: 5.8 s of CPU and a 1.5 MB response,
#: 200 OK, nothing logged. It is cubic in n, so n=64 is eight times that, and
#: anyone who can put four sub-300-byte files in the vault (`PUT /pages`, an
#: MCP write tool, or Obsidian/Dropbox dropping them in -- all of which this
#: app treats as the normal way content arrives) can aim it at the one process
#: that serves every page (AGENTS.md: "One worker, one process, per
#: WIKI_ROOT").
#:
#: 1000 rather than the orphan scan's 200: that budget is spent on EVERY page
#: of the vault in one request, and `storage/local.py`'s own comment already
#: flags 200 as possibly cramped for a legitimate MOC page transcluding many
#: DISTINCT notes -- which is exactly the page a reader opens here. Measured
#: with this ceiling in place: the n=32 shape above answers 422 in 0.17 s
#: instead of 200 in 5.8 s, and n=64 costs the same 0.17 s.
#:
#: It bounds the COUNT, not the bytes, and that is the honest limit of it:
#: 1000 expansions of an 18,320-byte note is a 0.94 s, 18.6 MB response
#: (measured), still a 200. The orphan scan pairs its count with
#: `_MAX_ORPHAN_EMBED_BYTES`; this path has no byte budget, and a single
#: enormous page has never had one here either.
#:
#: How many `![[...]]` expansions one render may perform, counted through
#: every level of nesting. Lives here, with the other two things a route
#: gathers before it renders, because BOTH routes that render a page have
#: to spend the same budget: the editor's preview would otherwise be able
#: to succeed on a document the page view then refuses (or the reverse),
#: which is the one failure a live preview must not have. It was
#: `views._MAX_VIEW_EMBED_EXPANSIONS` while the page view was the only
#: renderer; the rename drops the "VIEW" that stopped being true.
#:
#: An absolute number, pinned as one (not derived from the constant) by
#: tests/test_main.py::test_the_page_view_bounds_transclusion_fan_out --
#: which also pins that the two routes read this one name.
#:
#: `render.py` still describes the PAGE VIEW as the unbounded caller, in
#: three places written when it was: `embed_context`'s "Omit it for
#: ordinary page rendering", `_EmbedContext`'s "None means unbounded,
#: which is what ordinary page rendering uses", and `_embed_source_body`'s
#: "Only a caller that set a cap can reach this, and the page view sets
#: none". All three were true until round 49 and this line is the
#: counterexample; correcting them is a render.py change.
MAX_EMBED_EXPANSIONS = 1000


def asset_paths(storage: WikiStorage) -> list[str] | None:
    """The attachment list `render_page_html()` resolves `![[image.png]]` against.

    `list_asset_paths()` is deliberately not on the `WikiStorage` ABC (see its
    own docstring), so this asks the same way `routers/assets.py` does. It
    differs in what it does with the answer: serving an asset from a backend
    that has none is a 501, but RENDERING against one is not an error at all
    -- it is exactly the pre-attachment behaviour, embeds using their target
    text verbatim. Degrading beats failing on the most-hit route in the app.

    A storage error degrades the same way. An attachment that renders at its
    literal path is a possibly-broken image; a raised exception here would be
    a 500 error page for an article whose prose is perfectly fine.
    """
    if not isinstance(storage, LocalFileStorage):
        return None
    try:
        return storage.list_asset_paths()
    except (StorageAccessError, StorageMisconfiguredError):
        return None


def embed_source(storage: WikiStorage):
    """The page reader `render.embed_context()` needs to transclude `![[Note]]`.

    Every storage failure degrades to `None`, which the renderer turns into an
    in-place "could not be read" notice for that one embed. That is the right
    blast radius: an unreadable embedded page is a problem with a fragment of
    the article, not a reason to fail the whole request the way letting these
    propagate would (the caller's own try/except wraps the top-level read and
    would turn any of these into a full 500 error page).
    """

    def read(path: str) -> str | None:
        try:
            return storage.read_page(path).content
        except (*PAGE_LEVEL_READ_ERRORS, StorageMisconfiguredError):
            # Deliberately WIDER than `PAGE_LEVEL_READ_ERRORS` alone (round
            # 46) -- expressed as an extension of it, not a fully independent
            # literal tuple, so a future addition to that shared constant
            # reaches this except too instead of needing separate, easy-to-
            # forget upkeep here. `StorageMisconfiguredError` is added on top
            # deliberately: this is a single-embed, view-time degrade-
            # everything policy (this function's own docstring above), unlike
            # the orphan scan's page-level/deployment-level split that
            # `PAGE_LEVEL_READ_ERRORS` itself exists to draw.
            return None

    return read
