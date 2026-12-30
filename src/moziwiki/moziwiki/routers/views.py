"""Server-rendered HTML views — the 4 screens from docs/SPEC.md §5.3:
page list, page view, page edit, and history/diff. Plus a few small extras
that fall out of the same on-the-fly philosophy: a tag index, a
recent-changes page, a search screen, and a link-graph view.

Jinja2 templates (moziwiki/templates/, see moziwiki/templating.py for why a
template engine is worth the one dependency here) and no JS framework.
Every SCRIPT FILE this app ships is a `.js` file under templates/js/ --
each a real file, read at import by templating.py and inlined verbatim by
whichever template needs it. Stated as that property rather than as a
count: this sentence used to say "two places" while there were four,
because the number rots every time a script is added and the property does
not (AGENTS.md makes the same move for templating.py's `Markup` calls).

"Script file", not "the inline JavaScript this app ships IS the set of
`.js` files under templates/js/", which is what this sentence claimed until
round 49 and was never true. Four templates also write JavaScript
LITERALLY, and none of it is a file here: graph.html's own `<script>`
declaring `GRAPH_DATA` from `json_for_script`, edit_page.html's two `const`
declarations wrapped around `EDIT_SAVE_JS` (its own comment says as much,
calling `json_for_script` "the single audited definition both inline
scripts share") plus its Save button's `onclick=`, view_page.html's
`DOMContentLoaded` wrapper around `MERMAID_JS`, and katex_head.html's
`onload=`. So an auditor who read the old sentence as "reviewing
templates/js/ covers this app's client-side surface" was reading past all
four, and two of them are HTML ATTRIBUTES, where the escaping rules are not
a `<script>` body's. That is a false claim about the enumeration and not an
open hole: no HTML sink lives in any of them today (checked directly --
`innerHTML`/`outerHTML`/`insertAdjacentHTML`/`document.write`/`srcdoc`
appear nowhere in templates/*.html), and every value interpolated into one
goes through `json_for_script`. Prose, not a second enumerated set, because
nothing walks the templates for a literal `<script>` body yet; the guard
below cannot see them and neither can AGENTS.md's
`test_every_html_sink_in_the_page_scripts_is_declared`, which walks
templates/js/*.js.

page_url.js builds page addresses for the other scripts, as `markup.page_url()`
does for the templates.

Two of the script files carry reasoning worth knowing from here: the
edit page's Save button (edit_save.js), which just `fetch()`s the existing
`PUT /pages/{path}` JSON API rather than duplicating write_page's logic
behind a second, form-POST code path (see `edit_page_view`); and the graph
page (graph.js), which drives a vendored Cytoscape.js
(`moziwiki/static/vendor/`, see that directory's README) rather than the
hand-rolled SVG force layout this
used to be — the interactive feature set (zoom/pan, local/N-hop graph, tag
nodes, search-filter, orphan toggle, force sliders) isn't worth
hand-rolling, but the "no persisted index, compute on the fly" philosophy
(docs/SPEC.md §4) still applies to the *data* (storage.get_link_graph) —
only the rendering gained a dependency, not the data model. The other three
do not, and this paragraph names every file in that directory -- an
enumeration again, and safe as one only because something checks it now. It
said "all five" while there were six, and round 56 replaced the count rather
than bumping it: the guard below pins the SET, so a number here can only ever
be a second, unchecked claim about the same directory. Naming a few of them was
explicitly not a claim to have named them all for as long as nothing did:
the prose here had rotted twice, round 47 replacing a count with the property
above and round 48 finding the sentence beside it ("the other two") rotted
the same way, past office_preview.js. The guard is
tests/test_wiki_views.py::test_the_views_docstring_names_every_inline_script_this_app_ships
-- it fails if a script is added, removed or renamed without this list
following it, and pins the property itself as well: each of those files is
read into a `templating.env` global and inlined by a template, and no global
carries a script from anywhere else. That is the only direction it checks --
it reads the `.js` directory, this docstring and `templating.env.globals`,
and never opens a template looking for a `<script>` body -- which is exactly
why the four literal snippets above are named in prose here instead.

sidebar.js ships on EVERY screen here that renders a sidebar (base.html),
mermaid_init.js on any page view whose content needs it -- and, since the
editor gained a live preview, on the edit screen unconditionally, where it
is inert until editor.js hands it a pane (the file is a function on
`window` now, called by both, so its mermaid configuration has one home)
-- editor.js on the edit screen beside edit_save.js, and
office_preview.js — the largest of them, and the only script
here that assigns `innerHTML` (AGENTS.md's
`test_every_html_sink_in_the_page_scripts_is_declared` is that boundary's
guard) — on any page view carrying an Office embed (`needs_office`, in
`view_page` below), and backlinks.js on any page view that did NOT compute its
backlinks (the ordinary case, see `view_page`'s `backlinks` parameter). So
"which inline scripts does a given response carry" is answered by the
templates, not by this list.

Everything in this module now returns DATA to a template rather than
assembling HTML strings: the helpers below build page trees, TOC entries,
diff line classifications and graph node lists, and the templates decide how
those look. That split is the point of the Jinja port — escaping is the
template's job and happens by default, instead of depending on every
interpolation site in this file remembering to call `html.escape()`.

Route registration order matters here exactly the way it does in
routers/pages.py (see that file's module docstring): `/edit` and
`/history` are literal suffixes a valid `*.md` page path can never end
with, so — like `/history`/`/diff` in pages.py — they're safe by
construction as long as they're declared before the bare view route below.
`/versions/{version:version}`, now only a redirect for old links, reuses the same custom "version" path
converter both this module and pages.py register — each imports
`moziwiki.converters` directly (see that module's docstring for why it was
split out of pages.py specifically so this module *wouldn't* have to
depend on pages.py being imported first), so the registration runs
regardless of router import order in main.py. Needed here for the same
reason it's needed in pages.py: the plain default converter matches any
non-slash text, including one ending in `.md`, which would otherwise let
this route hijack a real page whose path happens to contain a `versions`
segment. Don't reorder these routes, and don't drop `:version`.
"""

import re
import unicodedata
from dataclasses import asdict
from html.parser import HTMLParser
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from moziwiki import (
    converters,  # noqa: F401 -- imported for its registration side-effect, not used by name
    markup,
    render,
)
from moziwiki.config import Settings, get_settings
from moziwiki.dependencies import get_storage
from moziwiki.plugins import Wiki, load
from moziwiki.render_diff import diff_rendered
from moziwiki.render_inputs import MAX_EMBED_EXPANSIONS, asset_paths, embed_source
from moziwiki.routers.pages import _clarify_error_for_malformed_version
from moziwiki.schemas import _MAX_PREVIEW_BYTES as MAX_PREVIEW_BYTES
from moziwiki.storage.base import LinkGraph, PageContent, WikiStorage
from moziwiki.storage.exceptions import (
    PAGE_LEVEL_READ_ERRORS,
    InvalidPagePathError,
    PageEncodingError,
    PageNotFoundError,
    StorageAccessError,
    StorageCorruptionError,
    StorageMisconfiguredError,
    VersionNotFoundError,
)
from moziwiki.storage.local import _for_simple_rcs
from moziwiki.templating import error_response, html_response, version_label

router = APIRouter(include_in_schema=False)


def _diff_pieces(diff_text: str) -> list[dict]:
    """Classifies a unified diff line by line (`+`/`-`/`@@`) into the pieces
    history.html renders, WITHOUT escaping or wrapping anything itself — the
    template does both, so the "which line gets which class" logic here works
    on plain text and never has to reason about escaped output.

    `sep` is what replaces a uniform `"\\n".join(...)`: `.diff-add`/
    `.diff-del`/`.diff-hunk` (wiki.css) are `display: block` (needed so their
    background tint spans the full row width, not just the text itself), and
    a block-level element already starts its own new line in the flow on both
    sides, with no whitespace needed around it — so an explicit newline placed
    right after one of those spans' closing tag is a SEPARATE, ADDITIONAL line
    break that `white-space: pre` (the `<pre>` this renders into) faithfully
    renders as its own visible blank row, on top of the one the span's own
    block layout already produced. Before this was fixed, EVERY colored line
    (every hunk header, every added/removed line -- i.e. essentially every
    line that matters in a diff) got a spurious blank row directly underneath
    it, turning a multi-line change into a sparse, double-spaced list that
    reads as broken and obscures which lines belong together (found auditing
    this in round 15, confirmed by measuring real DOM row positions in a
    browser). A separator is only needed between two PLAIN (non-block) lines
    -- e.g. two adjacent unchanged context lines -- which have no block box of
    their own to supply that break.
    """
    pieces: list[dict] = []
    prev_was_block = False
    for i, line in enumerate(diff_text.splitlines()):
        if i < 2:
            # The first two lines of a non-empty unified diff are ALWAYS
            # the "--- Version X" / "+++ Version Y" file headers --
            # difflib.unified_diff() (SimpleRCS's diff(), used by
            # storage/local.py's diff_versions()) emits both
            # unconditionally whenever there's any difference to show at
            # all (an empty diff_text -- no headers emitted -- is what
            # this function's only caller already special-cases before
            # ever calling this). Classified by POSITION, not by
            # `line.startswith(("+++", "---"))`: a content line that
            # itself starts with "++"/"--" (a C-style `++i`, a literal
            # "--" divider, "++emphasis++" text) becomes "+++<rest>"/
            # "---<rest>" once prefixed with its own single +/- diff
            # marker -- indistinguishable from a real header under a
            # prefix check, which used to render it unstyled (reading as
            # a no-op header line) instead of green/red, even though it's
            # a genuine content change (found auditing this in round 13).
            css_class, is_block = "", False
        elif line.startswith("+"):
            css_class, is_block = "diff-add", True
        elif line.startswith("-"):
            css_class, is_block = "diff-del", True
        elif line.startswith("@@"):
            css_class, is_block = "diff-hunk", True
        else:
            css_class, is_block = "", False
        pieces.append(
            {"cls": css_class, "text": line, "sep": bool(pieces) and not prev_was_block and not is_block},
        )
        prev_was_block = is_block
    return pieces


# -- shell chrome: left page-tree nav + right "on this page" TOC --------------
#
# The other AxFlow/Nextra structural piece this project's screens borrow
# (see templating.py's module docstring for the color/font side of that same
# reference): a persistent left sidebar listing every page, and — on the
# rendered page view specifically — a right-hand nav of that page's own
# headings. Both are computed on the fly from data every screen already has
# (list_page_paths(), the page's own rendered HTML), not a second index —
# same "no persisted index" discipline as backlinks/recent-changes/graph
# (docs/SPEC.md §4).


def _sidebar_page_tree(paths: list[str]) -> dict:
    """Nests flat page paths ("notes/hello.md") by folder segment.

    `""` is used as the leaf-list key at each level (a real folder segment
    can never be empty -- LocalFileStorage._normalize_rel_path rejects
    empty path segments -- so it can't collide with one)."""
    root: dict = {"": []}
    for path in paths:
        segments = path.split("/")
        node = root
        for segment in segments[:-1]:
            node = node.setdefault(segment, {"": []})
        node[""].append(path)
    return root


def _sidebar_model(storage: WikiStorage, current_path: str | None = None) -> dict:
    """Data for the persistent left nav (base.html's `sidebar`), shown on
    every screen -- `current_path` highlights the page being viewed, if any
    (screens with no single "current" page, e.g. the tag index, just pass
    None). Rendered by _macros.html's `sidebar_nav`/`sidebar_tree`."""
    # Resolved here, once, rather than at every `path == current`
    # comparison inside the sidebar_tree macro -- `current_path` is the
    # raw route parameter straight from the incoming request URL
    # (threaded through unchanged from view_page(path)/edit_page_view(path)/
    # history_view(path)/etc.), while `paths` (and therefore each `path`
    # compared against it) is the as-stored composition from
    # list_page_paths(). A normalization-folding filesystem (this
    # project's own macOS/APFS dev target, and network/cloud-sync mounts)
    # can serve the identical file successfully under two
    # different-but-canonically-equivalent Unicode compositions, so
    # read_page() (called by view_page()) can succeed with a normal 200
    # via the filesystem's own folding lookup while a raw `==` still
    # fails to recognize the SAME page in the sidebar -- a working page
    # view whose own nav entry silently fails to show it's the active one
    # (found auditing this in round 21; same underlying gap as
    # graph_view()'s `focus` param a few hundred lines below, and the same
    # NFC-normalization discipline get_backlinks()/get_link_graph()/
    # tag_view()'s incoming tag param already apply to this exact class of
    # comparison).
    if current_path is not None:
        current_path = unicodedata.normalize("NFC", current_path)
    try:
        paths = storage.list_page_paths()
    except (StorageMisconfiguredError, StorageAccessError):
        # This function is called from literally every route in this file
        # (most of them multiple times: once per except-branch, once more
        # in the success-path return). Every route's *first* storage call
        # is already wrapped to catch StorageMisconfiguredError and render
        # a full error page instead -- but if WIKI_ROOT becomes unusable
        # only *after* that first call already succeeded (a network/FUSE-
        # mounted root unmounting mid-request, a permission change race),
        # every one of those routes' LATER calls into this function --
        # most visibly the final `sidebar=_sidebar_model(...)` in each
        # route's own success-path return statement -- used to raise this
        # same exception straight past this file's own error handling,
        # falling through to the app-wide raw-JSON 500 handler instead of
        # the styled HTML shell every other StorageMisconfiguredError case
        # here already gets (found auditing this in round 13). Degrading
        # to an error-state sidebar here, rather than propagating, closes
        # this off at the one call site nearly every route shares, instead
        # of needing the identical guard repeated at each of their own
        # success-path return statements.
        #
        # StorageAccessError added in round 19: list_page_paths() itself
        # started raising it (round 18) whenever its per-entry directory-
        # collision filter hits a permission/OS error on any ONE page
        # encountered mid-scan -- but nothing in this file was updated to
        # catch the new exception type, so a transient permission blip on
        # any single page (the exact "Dropbox/JuiceFS-synced or admin-
        # locked-down subtree" scenario storage/local.py's own docstring
        # already treats as real) turned almost the entire wiki's UI into
        # an unstyled raw-JSON 500, since this function backs the sidebar
        # on nearly every screen. Same degrade-gracefully treatment as
        # StorageMisconfiguredError, for the identical reason.
        return {"state": "error"}
    if not paths:
        return {"state": "empty"}
    if current_path is not None and current_path not in paths:
        # Both sides folded, not just the incoming one -- found auditing
        # this in round 47. Round 21 above normalized `current_path` on
        # the assumption that as-stored is already NFC; it need not be.
        # `_normalize_rel_path` does no Unicode normalization and
        # list_page_paths() hands back `fs_path.relative_to(root)`
        # verbatim, so a page whose filename is NFD-composed on disk is
        # listed (and linked) as NFD -- and normalizing only the query
        # side moved the mismatch to the other direction instead of
        # closing it, losing the `active` highlight AND round 44's
        # `aria-current="page"` on every screen for that page. Exact `==`
        # first (the `not in paths` guard above), the folded scan only as
        # a fallback, and the as-stored spelling is what gets returned --
        # the macro compares it against `paths`, and its `href` has to
        # keep the composition the filesystem actually uses.
        current_path = next(
            (path for path in paths if unicodedata.normalize("NFC", path) == current_path),
            current_path,
        )
    return {"state": "tree", "count": len(paths), "tree": _sidebar_page_tree(paths), "current": current_path}


_TOC_HEADING_RE = re.compile(r'<h([23]) id="([^"]*)">(.*?)</h\1>', re.DOTALL)
_STRIP_TAGS_RE = re.compile(r"<[^>]+>")
_ALT_TEXT_RE = re.compile(r'alt="([^"]*)"')

# HTML5 void elements: opened but never closed (no matching end tag is ever
# emitted, e.g. render.py's own embed renderer produces a bare `<img ...>`
# with no `</img>`) -- used by `_ContainerAwareH1Finder` below to know which
# open tags must NOT be pushed onto its container stack, since nothing
# would ever pop them back off.
_VOID_HTML_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)


class _ContainerAwareH1Finder(HTMLParser):
    """Scans server-rendered `content_html` for a genuine TOP-LEVEL
    `<h1>` -- one that ISN'T nested inside a `<blockquote>` (a plain
    quote) or a callout (`<div class="callout ...">`/
    `<details class="callout ...">`, see callout.py's `render_callout()`)
    -- used by `view_page()`'s `needs_fallback_h1` logic below.

    Found auditing this in round 38: a level-1 heading nested inside a
    blockquote or callout (e.g. `"> # Nested Title"`) renders as a real
    `<h1 id="...">` too, via render.py's `_make_heading_id_hook` -- so the
    naive `"<h1" in content_html` substring check the fallback used to
    rely on wrongly treated that as "this page already has its own title
    heading" and suppressed the fallback, even though that h1 is
    semantically unrelated quoted/nested content, not the page's own
    title. The result: a page whose body has no TOP-LEVEL "# Title" of
    its own, but happens to contain a nested h1 anywhere, ended up with
    NO heading anywhere that actually identifies the page being viewed --
    reintroducing, for this specific content shape, the exact
    accessibility failure round 24's own fix (this function's call site)
    was written to close.

    A real container STACK, not a flat "have we seen ANY blockquote/
    callout open tag yet" flag: `content_html` can legitimately close one
    blockquote/callout and open an unrelated LATER one, or nest one
    inside another, and only a stack correctly answers "is the h1 we're
    looking at RIGHT NOW actually inside one of them" for every one of
    those shapes -- a flat flag would wrongly keep treating a genuinely
    top-level h1 that merely FOLLOWS some earlier, already-closed
    blockquote/callout as still "inside" one.

    Every open tag (not just container ones) is pushed, and every
    matching close tag pops -- not just an increment/decrement scoped to
    blockquote/div/details specifically -- because `content_html` can
    contain OTHER divs unrelated to callouts (render.py's own math-block
    renderer emits `<div class="math">...</div>`): naively decrementing a
    "container depth" counter on ANY `</div>`, regardless of whether that
    specific div was ever counted as a container, would let an unrelated
    math div closing WHILE still genuinely inside a real callout
    prematurely pop the callout's own container state. Void elements
    (`_VOID_HTML_TAGS`, e.g. `<img>`) are the one deliberate exception --
    they never get pushed, since nothing would ever pop them back off.

    Uses the standard-library `html.parser.HTMLParser`, not a regex-based
    nesting scan: this is genuinely about correctly matching arbitrary
    opening/closing tag pairs -- exactly the class of problem regexes are
    famously unfit for -- and `content_html` is this server's OWN
    rendered, well-formed output (not adversarial input to defend
    against), so the standard-library parser is the right-sized tool: no
    third-party HTML-parsing dependency, no hand-rolled depth-counting
    that an unrelated nested tag could quietly desynchronize.
    """

    def __init__(self) -> None:
        super().__init__()
        self._container_stack: list[bool] = []
        self.found_top_level_h1 = False

    def _inside_a_container(self) -> bool:
        return any(self._container_stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "h1" and not self._inside_a_container():
            self.found_top_level_h1 = True
        if tag not in _VOID_HTML_TAGS:
            self._container_stack.append(self._is_container(tag, attrs))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # An explicitly self-closed tag (`<tag ... />`) is dispatched HERE
        # by HTMLParser, never to handle_starttag() -- it never gets a
        # matching handle_endtag() call either way, so nothing needs
        # pushing onto the stack regardless of the void-tags list above.
        # mistune's own output never actually self-closes an <h1> this
        # way, but this keeps the h1 detection itself correct if that
        # ever changed.
        if tag == "h1" and not self._inside_a_container():
            self.found_top_level_h1 = True

    def handle_endtag(self, tag: str) -> None:
        if tag not in _VOID_HTML_TAGS and self._container_stack:
            self._container_stack.pop()

    @staticmethod
    def _is_container(tag: str, attrs: list[tuple[str, str | None]]) -> bool:
        # `li`/`ul`/`ol` -- found auditing this in round 40: mistune
        # legally renders an ATX heading as the first block of a list
        # item (`"- # Title"` -> `"<li><h1 id=\"...\">Title</h1></li>"`,
        # verified directly against the real renderer, same for an
        # ordered list's `"1. # Title"`) -- the identical accessibility
        # class of bug rounds 24/38 already fixed for blockquote/callout,
        # just left open for list items until now. `li` alone is the one
        # that actually matters (mistune never places an `<h1>` directly
        # under `<ul>`/`<ol>` without an intervening `<li>`), but `ul`/
        # `ol` cost nothing extra to include and match this method's own
        # existing "mark every relevant wrapper, not just the minimal
        # one" style (`div`/`details` are both marked for callouts below,
        # even though only one of the two ever actually wraps a given
        # callout).
        if tag in ("blockquote", "li", "ul", "ol"):
            return True
        if tag in ("div", "details"):
            # `wiki-embed` alongside `callout` -- found auditing this in
            # round 47: render.py's block-transclusion renderer wraps a
            # whole-line `![[Note]]` in `<div class="wiki-embed">`, so a
            # transcluded page's own `# Title` used to be counted as the
            # HOST page's top-level h1 and suppressed the fallback. That
            # is a worse shape of the same bug than the blockquote/list
            # cases above: the surviving h1 isn't merely unrelated nested
            # content, it is *another page's title*, so a page whose body
            # is (say) some prose plus `![[Note]]` ended up with its only
            # h1 naming a different page, and a screen-reader user
            # navigating by heading was told they were on "Note".
            classes = (next((value for name, value in attrs if name == "class"), "") or "").split()
            return "callout" in classes or "wiki-embed" in classes
        return False


def _content_has_a_top_level_h1(content_html: str) -> bool:
    parser = _ContainerAwareH1Finder()
    parser.feed(content_html)
    return parser.found_top_level_h1


def _toc_items(content_html: str) -> list[dict]:
    """Entries for the right-side "on this page" nav (view_page.html), built
    by scanning the already-rendered HTML for h2/h3 ids rather than adding a
    second traversal in render.py -- the ids markup/render.py assigns
    (`markup.unique_id`, shared with block references, see render.py) are
    already sitting right there in the output. h1 (the page's own title,
    already shown as the article heading) is skipped, matching Nextra's own
    on-this-page convention of starting at h2.

    `text` comes back as already-escaped HTML text with inner markup stripped
    (a wikilink inside a heading becomes its plain label) -- view_page.html
    renders it with `|safe` for that reason; re-escaping would turn a
    heading's `&amp;` into `&amp;amp;`."""
    items: list[dict] = []
    for level, heading_id, inner in _TOC_HEADING_RE.findall(content_html):
        text = _STRIP_TAGS_RE.sub("", inner).strip()
        if not text:
            # A heading whose only content is an image/embed (e.g.
            # `## ![[pic.png]]`) strips down to nothing here, even though
            # it's a real, visibly-rendered heading with a genuine `id`
            # attribute in the article -- reachable by a direct #id link,
            # just invisible in the very nav that's supposed to enumerate
            # this page's headings. Falling back to the image's own `alt`
            # text (already HTML-escaped by render.py's embed renderer, so
            # used as-is here just like `text` above -- not re-escaped)
            # keeps the entry instead of silently dropping it (found
            # auditing this).
            #
            # `finditer()` over EVERY `alt="..."` in the heading, not
            # `.search()`'s first match alone -- found auditing this in
            # round 39: a heading can contain more than one image (e.g.
            # `## ![](decorative.png)![](real.png "caption")`), and
            # `.search()` only ever looked at the FIRST one -- if THAT
            # image's `alt` happened to be empty (a legitimate, common
            # choice for a purely decorative image), the heading was
            # dropped from the TOC entirely even when a LATER image in the
            # exact same heading had perfectly good, usable alt text that
            # could have supplied the fallback. Uses the first NON-EMPTY
            # one found, in document order.
            text = ""
            for alt_match in _ALT_TEXT_RE.finditer(inner):
                candidate = alt_match.group(1).strip()
                if candidate:
                    text = candidate
                    break
            if not text:
                continue
        items.append({"level": level, "id": heading_id, "text": text})
    return items


# -- page list ----------------------------------------------------------------


def _unused_new_page_path(existing_paths: set[str]) -> str:
    """Picks a page path for the "New page" button to link to that doesn't
    collide with a real page.

    Found auditing this: the button used to link to a hardcoded
    "untitled.md" unconditionally -- nothing stops an author from actually
    creating a page at that exact path, and if one exists, clicking "New
    page" silently opened *that* page's real content for editing instead
    of a blank one (edit_page_view only shows a blank textarea on
    PageNotFoundError -- see its own docstring), risking an accidental
    edit/overwrite by someone who thought they were starting fresh.
    Falls back to "untitled-2.md", "untitled-3.md", etc. -- the first one
    that isn't already taken.
    """
    if "untitled.md" not in existing_paths:
        return "untitled.md"
    i = 2
    while f"untitled-{i}.md" in existing_paths:
        i += 1
    return f"untitled-{i}.md"


@router.get("/")
def site_root() -> RedirectResponse:
    """The site root, which had no route at all until round 56.

    `GET /` answered FastAPI's own default -- 22 bytes of
    `{"detail":"Not Found"}` -- as did `/index.html`, `/Home` and
    `/favicon.ico`, while `/wiki/DoesNotExist.md` right beside them got this
    app's full styled HTML error page. The first address anyone types is the
    one address that answered like a broken API.

    A REDIRECT rather than the page list rendered here, and that is not
    tidiness: `base.html`'s wordmark and its "All pages" nav link are both
    hardcoded `href="/wiki"`. Render the list at `/` and the reader sits at
    an address that every link in their own shell disagrees with -- the
    wordmark they just came from is now a link away from where they are.
    (Not the sidebar's `current_path` highlight, which is sometimes offered
    as this argument and is not one: `list_pages_view` passes no
    `current_path` at all.)

    **307, not 308.** A permanent redirect is cached indefinitely by
    browsers and proxies, which would make "the start page is configurable"
    -- a decision nobody has taken, and this vault has no top-level
    `Home.md` to take it in favour of -- irreversible in every client that
    ever visited. A 307 costs one extra round trip and keeps that decision
    open. Do not "clean this up" to a 308;
    `test_the_site_root_redirects_rather_than_rendering_a_second_page_list`
    excludes 301/308 for exactly that reason.

    **No catch-all `/{path:path}`, and no `Accept` negotiation** -- the two
    obvious generalisations of this fix, both measured and both refused. A
    catch-all turns `POST /typo` from a 404 into `405 Allow: GET`: an
    `Allow` header manufactured for a route that answers nothing, which is
    precisely what `errors._route_matches_regardless_of_method` was written
    in round 42 to stop this app from claiming. And negotiating on `Accept`
    would drag `assets.py`'s dead-attachment 404s into HTML, because they
    come out of the same handler; the JSON API's 404s have to stay JSON. So
    HTML is decided by PATH PREFIX, and an unmatched URL stays JSON on
    purpose -- `tests/test_errors.py`'s
    `test_an_unmatched_url_answers_json_and_claims_no_methods` is where that
    rule is pinned, next to the `Allow`-header knowledge it belongs with.

    `/wiki/` (with the trailing slash) is deliberately untouched: it matches
    the greedy `/wiki/{path:path}` route with `path=""` and already draws
    this app's styled HTML 400.

    The literal `"/wiki"` ignores `root_path`, deliberately -- every
    internal link in this app is a hardcoded absolute path, so a root-aware
    `request.url_for(...)` here would be the only one and would disagree
    with all of them. Do not "fix" it.
    """
    return RedirectResponse("/wiki", status_code=307)


@router.get("/wiki")
def list_pages_view(storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    try:
        pages = storage.list_pages()
    except (StorageMisconfiguredError, StorageAccessError) as exc:
        # Same "HTML shell, not raw JSON" reasoning as every other storage
        # exception this file catches (InvalidPagePathError/
        # PageEncodingError/StorageCorruptionError) -- found auditing this
        # in round 10: StorageMisconfiguredError was never included in any
        # of the 8 routes in this file. No `sidebar=` here (unlike those
        # other handlers): _sidebar_model(storage) itself calls
        # list_page_paths(), which is exactly what would raise this same
        # exception again -- the degrade-to-no-sidebar path error_response()
        # already supports for exactly this "storage itself is unusable"
        # case. StorageAccessError added in round 19 -- list_pages() calls
        # list_page_paths() first, which can raise it (round 18) on a
        # single page's permission blip mid-scan; this was the one
        # remaining call site never given the same treatment as
        # _sidebar_model's own identical fix.
        return error_response(500, str(exc))
    return html_response(
        "list_pages.html",
        title="Wiki",
        pages=sorted(pages, key=lambda p: p.path),
        new_page_path=_unused_new_page_path({p.path for p in pages}),
        sidebar=_sidebar_model(storage),
    )


def _version_or_error_page(storage: WikiStorage, path: str, version: str) -> PageContent | HTMLResponse:
    """One historical version, or the styled HTML error page for why not.

    Two screens read a version now -- `view_page` displays one (`?rev=`), and
    `edit_page_view` prefills the editor from one (`?version=`) so an author
    can put an old revision back. Both owe the caller the same thing on
    failure: this app's HTML shell rather than the app-wide raw-JSON
    handler. Written once here, because the second copy of an eight-year
    ladder is where the two stop agreeing -- this one took four separate
    rounds (7, 8, 10, 12) to become complete, and each of those rounds found
    the gap by auditing every route in this file one at a time.

    Deliberately NO `except PageEncodingError`: `get_version()` decodes with
    `errors="replace"` (storage/local.py), so it cannot raise it -- the only
    raise site is `read_page()`. A branch for it here would be unreachable
    code masquerading as care, which is the exact drift this helper exists
    to stop.
    """
    try:
        return storage.get_version(path, version)
    except (PageNotFoundError, VersionNotFoundError) as exc:
        return error_response(404, str(exc), sidebar=_sidebar_model(storage, path))
    except InvalidPagePathError as exc:
        return error_response(400, str(exc), sidebar=_sidebar_model(storage))
    except StorageCorruptionError as exc:
        # Same "HTML shell, not raw JSON" reasoning as InvalidPagePathError
        # above -- get_version() can raise this too (a corrupted .srcs
        # file), and this route was one of the two missed when
        # StorageCorruptionError handling was added everywhere in round 7
        # (see history_view's identical fix, added in round 8).
        return error_response(500, str(exc), sidebar=_sidebar_model(storage, path))
    except StorageMisconfiguredError as exc:
        # Same reasoning again -- found auditing this in round 10, missed
        # across all 8 routes in this file. No `sidebar=` -- see
        # list_pages_view's identical fix for why.
        return error_response(500, str(exc))
    except StorageAccessError as exc:
        # Same reasoning as edit_page_view's identical fix -- found
        # auditing this in round 12: never imported into this file at all.
        return error_response(500, str(exc), sidebar=_sidebar_model(storage, path))


def _is_current_version(storage: WikiStorage, page: PageContent) -> bool:
    """False for every version of a page that is deleted or cannot be read now.

    The text counts too: a file changed outside the wiki still has the number
    of its last recorded version until the next capture.
    """
    try:
        live = storage.read_page(page.path)
        # As history stores it: a file saved outside need not end in a newline.
        return live.version == page.version and _for_simple_rcs(live.content) == _for_simple_rcs(page.content)
    except (*PAGE_LEVEL_READ_ERRORS, StorageMisconfiguredError):
        return False


# -- suffixed routes: must come before the bare "/wiki/{path:path}" view below --


@router.get("/wiki/{path:path}/edit")
def edit_page_view(
    path: str,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
    # "Open this editor prefilled with an OLD version of the page" -- the
    # one way, anywhere in this app, to put a previous revision back
    # (round 56). No `description=`: this router is `include_in_schema=False`,
    # so nothing publishes it; the prose lives at the use site below.
    from_version: Annotated[str | None, Query(alias="version")] = None,
) -> HTMLResponse:
    path = markup.page_path_from_url(path)
    # `version`, alongside `content` -- found auditing this in round 31:
    # this was the ONLY thing `storage.read_page()`'s return value was
    # ever used for below (`content`), even though `page.version` was
    # sitting right there. Threaded through to the client below
    # specifically so `saveWikiPage()` can send it back as `If-Match` --
    # see templates/js/edit_save.js for why this browser UI was the ONE
    # place in the entire app that never used this API's own carefully-
    # built, heavily-tested RFC 7232 conditional-write protection at all,
    # silently defeating it for the one editing surface most real users
    # actually use.
    version: str | None
    try:
        page = storage.read_page(path)
        content = page.content
        version = page.version
        # Canonical path, not the raw URL parameter, from here on -- same
        # fix and reasoning as view_page()'s own identical one (round 22,
        # extended to this route in round 23): storage.read_page() returns
        # the RESOLVED path for a page reached through an internal-alias
        # symlink (round 21), and every link/identity built from `path`
        # below (the "Cancel" link, WIKI_PAGE_PATH used by the client-side
        # save script, the sidebar's active-highlight) needs to agree with
        # it, or the alias breaks each of those the identical way it broke
        # view_page()'s "Local graph" link before that fix.
        path = page.path
    except PageNotFoundError:
        content = ""
        # `None`, not `""` -- a page that doesn't exist yet has no
        # version to echo back as `If-Match` at all; `saveWikiPage()`
        # sends `If-None-Match: "*"` (create-only) for this case instead,
        # so a page someone else creates at this exact path between now
        # and Save still can't be silently overwritten either.
        version = None
    except InvalidPagePathError as exc:
        # Same reasoning as history_view/view_page's own
        # InvalidPagePathError handling below: left uncaught, this falls
        # through to the app-wide JSON handler in moziwiki/errors.py (400,
        # correct for the JSON API) and dumps raw application/json into
        # this HTML view instead of the wiki UI shell.
        return error_response(400, str(exc), sidebar=_sidebar_model(storage))
    except PageEncodingError as exc:
        # A page whose on-disk .md file isn't valid UTF-8 text -- same "HTML
        # shell, not raw JSON" reasoning as InvalidPagePathError above. There's
        # nothing sensible to prefill the editor with, so this is a full
        # error page rather than an empty textarea (which would look like
        # "new page" and risk silently overwriting the undecodable content).
        return error_response(422, str(exc), sidebar=_sidebar_model(storage))
    except StorageMisconfiguredError as exc:
        # Same reasoning again -- found auditing this in round 10, missed
        # across all 8 routes in this file. No `sidebar=` -- see
        # list_pages_view's identical fix for why.
        return error_response(500, str(exc))
    except StorageAccessError as exc:
        # A PermissionError (or similar OSError) reading this specific
        # page -- unlike StorageMisconfiguredError above, this doesn't mean
        # the whole root is broken, so `sidebar=` is safe here, same as
        # PageEncodingError just above. Found auditing this in round 12:
        # this exception (raised by _safe_exists()/read_page() since round
        # 10) was never imported into this file at all, so it fell through
        # to the app-wide raw-JSON 500 handler in every one of this file's
        # routes -- same "HTML shell, not raw JSON" gap StorageMisconfiguredError
        # itself had before round 10 fixed it here.
        return error_response(500, str(exc), sidebar=_sidebar_model(storage))

    if from_version is not None:
        # Reverting, round 56. SimpleRCS is this project's ONLY version
        # control (principle 1) and every screen is built around per-page
        # history -- and until this parameter nothing in any surface could
        # put an old version back. `version.html` rendered the old text in a
        # `<pre>` with two links and no way to act on it, so recovering from
        # a bad `(external edit)` capture (docs/SPEC.md:125 measured that one
        # writes "없던 일을 적은 버전" permanently into history) meant
        # hand-copying out of a browser.
        #
        # What comes from `from_version` is `content` AND NOTHING ELSE. In
        # particular `version` stays the LIVE page's -- it becomes
        # `WIKI_PAGE_VERSION`, which edit_save.js sends as `If-Match`, and an
        # old entity-tag there 412s for every version that is not HEAD, i.e.
        # for exactly the versions anyone opens this link on. `pages.py`'s
        # `_VERSION_ETAG_RESPONSE_HEADER` states the same rule for the JSON
        # API. So a revert is an ordinary FORWARD edit that happens to type
        # the old text: it appends a new version and rewrites nothing, which
        # is why this needed no new write path, no new storage method and no
        # `restore` route.
        #
        # `path = source.path` is kept for agreement, not for effect: no
        # input that reaches this line can currently make it change anything
        # (measured -- deleting the line leaves the whole suite green, and
        # both cases an earlier draft of this comment named as load-bearing
        # turn out not to be). get_version() returns the RESOLVED path
        # exactly as read_page() does, so on a live page reached through an
        # internal-alias symlink the successful read above already set `path`
        # to that same value; and on a DELETED page -- where `path` IS still
        # the raw URL parameter, nothing having canonicalized it -- there is
        # no live file left for _normalize_rel_path()'s resolve() to follow,
        # so it hands the same string back. The one shape that would differ,
        # a DANGLING alias symlink over a deleted page's surviving history,
        # never arrives here: _normalize_rel_path()'s round-36 guard answers
        # it 400 first (measured). The line stays because this route should
        # say what view_page says on the line right after its own call to
        # the same helper, and because that is the version that keeps being
        # right if the 400 above is ever relaxed.
        #
        # A deleted page needs no special handling at all, and deliberately
        # gets none: the live read 404s, `version` is already None, and
        # edit_save.js therefore sends `If-None-Match: "*"` (create-only). A
        # 1.0/1.1/[deleted]1.2 history restores at 1.3. That fills the
        # "future restore endpoint" storage/local.py:211 leaves the door open
        # for, without an endpoint.
        #
        # No `{version:version}` convertor guarding this one (unlike the
        # `/versions/{version}` route): it is a query parameter, and
        # `get_version` looks the string up in the PARSED history rather than
        # building a path from it -- `""`, `".."`, `"../../etc/passwd"` and
        # `"HEAD"` all come back VersionNotFoundError (measured, and pinned
        # by a test).
        #
        # KNOWN DEAD END, recorded rather than papered over (docs/SPEC.md
        # §5.3): if the LIVE `.md` is not valid UTF-8, the `PageEncodingError`
        # branch above returns 422 before this runs, so version.html offers
        # the link and the editor refuses it -- the corruption for which
        # reverting is most needed is the one case this cannot serve.
        source = _version_or_error_page(storage, path, from_version)
        if isinstance(source, HTMLResponse):
            return source
        content = source.content
        path = source.path

    # The completion list's data, sent with the page rather than fetched:
    # `GET /pages` would answer this, but it reads every page's SimpleRCS
    # HEAD metadata to do it, and the editor needs nothing but the names.
    # These two listings are the same walks the sidebar on this very
    # response already pays for, and the JSON is strictly smaller than the
    # sidebar tree rendered from it. Degrading to an empty list on a storage
    # failure is deliberate and matches `asset_paths()`: completion is
    # advisory, and an editor that refuses to open because a directory walk
    # failed would be a much worse answer than one that cannot suggest names.
    try:
        page_paths = storage.list_page_paths()
    except (StorageAccessError, StorageMisconfiguredError):
        page_paths = []

    attachments = asset_paths(storage) or []

    return html_response(
        "edit_page.html",
        title=f"Editing {markup.page_name(path)}",
        path=path,
        content=content,
        version=version,
        # The version `content` was taken FROM, or None on an ordinary edit.
        # Distinct from `version` right above on purpose -- the template says
        # so to the author, and only that; nothing about the save changes.
        from_version=from_version,
        page_paths=page_paths,
        asset_paths=attachments,
        preview_byte_cap=MAX_PREVIEW_BYTES,
        # The editor offers the upload affordance only where the route would
        # accept one. A button that always 403s is worse than no button: it
        # tells the author the wiki can do something it has been configured
        # not to do, and they find out by losing a drag.
        # The name only: this page is public and the mail is not.
        default_author=settings.default_author.partition(" <")[0],
        upload_enabled=settings.allow_upload,
        upload_max_bytes=settings.max_upload_bytes,
        # Sorted, and the SERVING allowlist rather than a list of its own --
        # the same `EMBEDDABLE_EXTENSIONS` object `routers/assets.py` checks
        # against (docs/SPEC.md §4.10 D5). A second copy here is how the
        # picker starts offering a type the route rejects.
        upload_extensions=sorted(markup.EMBEDDABLE_EXTENSIONS),
        # Gated on THE VAULT, not on the content this editor opened with --
        # which is not the looser answer it sounds like but the exact one.
        #
        # `view_page` can gate on its own rendered HTML because that page is
        # finished. An editor's content changes under it, and these assets are
        # inlined into this response, so there is no later moment to fetch
        # them at. Gating on the opened content therefore left a real hole:
        # type a new `![[report.xlsx]]` and the chip renders, resolves, and
        # then does nothing when clicked until you save and reload.
        #
        # The vault-wide question closes it, because a chip is only ever
        # emitted for an attachment that EXISTS -- `_asset_embed_element`
        # resolves the target first, and an unresolved `![[report.xlsx]]`
        # renders a "No such attachment" notice instead (measured, both
        # directions). A vault with no Office attachment pays nothing,
        # exactly as before, and cannot reach the hole either.
        #
        # ONE case is left, and it is a real one rather than a rounding of
        # the argument: `asset_paths()` answers None -- not an empty list --
        # on a backend that cannot enumerate attachments at all, and the
        # renderer's documented degrade for that is to embed the target text
        # VERBATIM, which does emit a chip (measured: `asset_paths=None`
        # renders `<a class="wiki-embed-office" href="/assets/report.xlsx">`
        # while `asset_paths=[]` renders the notice). So this is necessary
        # and sufficient for `LocalFileStorage`, the only backend that ships,
        # and merely necessary in general. `POST /preview`'s own
        # `needs_office` is what covers the difference: the editor compares
        # it against `WIKI_OFFICE_READY` and says so when they disagree,
        # rather than leaving a chip that looks like a button and is not.
        #
        # Decided by the same test render.py makes (`_asset_embed_element`),
        # against the same shared extension tuple -- not by a substring scan
        # of the markdown, which would fire on prose that merely names a file.
        needs_office=any(attachment.lower().endswith(markup.OFFICE_EXTENSIONS) for attachment in attachments),
        sidebar=_sidebar_model(storage, path),
    )


HISTORY_PAGE_SIZE = 20


@router.get("/wiki/{path:path}/history")
def history_view(
    path: str,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    a: str | None = None,
    b: str | None = None,
    # `str`, not `int`: a hand-typed `?count=x` must not answer this screen with JSON.
    count: str = "",
) -> HTMLResponse:
    path = markup.page_path_from_url(path)
    shown = max(int(count), HISTORY_PAGE_SIZE) if re.fullmatch(r"[0-9]{1,6}", count) else HISTORY_PAGE_SIZE
    try:
        entries = storage.get_history(path)
    except PageNotFoundError as exc:
        # Rendered as a full HTML page, not left to the app-wide JSON
        # exception handlers in moziwiki/errors.py: those are correct for
        # the JSON API, but would otherwise dump raw application/json into
        # this HTML view, breaking out of the wiki UI shell (no nav, no
        # styling) — the same reasoning view_page already applies for its
        # own PageNotFoundError case.
        return error_response(404, str(exc), sidebar=_sidebar_model(storage, path))
    except InvalidPagePathError as exc:
        # Same reasoning, different exception -- a malformed path (bad
        # characters, missing .md, a stale/hand-edited URL) shouldn't leak
        # JSON into this HTML view either. 400, matching what the app-wide
        # handler would have used anyway.
        return error_response(400, str(exc), sidebar=_sidebar_model(storage))
    except StorageCorruptionError as exc:
        # Same reasoning again -- a corrupted .srcs history file (see
        # storage/local.py's get_history) shouldn't leak raw JSON into this
        # HTML view either. Found auditing this in round 8: this route (and
        # the old-version view/the diff sub-section below) were the ones missed
        # when StorageCorruptionError handling was added to every storage
        # method in round 7 -- storage.py itself was covered everywhere,
        # but not every HTML view calling into it. 500, matching what the
        # app-wide handler would have used anyway.
        return error_response(500, str(exc), sidebar=_sidebar_model(storage, path))
    except StorageMisconfiguredError as exc:
        # Same reasoning again -- found auditing this in round 10, missed
        # across all 8 routes in this file. No `sidebar=` -- unlike
        # StorageCorruptionError just above (that one only means THIS
        # page's history is corrupted; storage itself, and therefore
        # _sidebar_model(storage, ...), is still fine), a misconfigured
        # root means _sidebar_model would just raise the same exception
        # again -- see list_pages_view's identical fix for the full
        # reasoning.
        return error_response(500, str(exc))
    except StorageAccessError as exc:
        # Same reasoning as edit_page_view's identical fix -- found
        # auditing this in round 12: never imported into this file at all,
        # so it fell through to the app-wide raw-JSON 500 handler. Like
        # StorageCorruptionError just above (not StorageMisconfiguredError),
        # this is scoped to THIS page's history, so `sidebar=` is safe.
        return error_response(500, str(exc), sidebar=_sidebar_model(storage, path))

    # Canonical path, not the raw URL parameter, from here on -- same fix
    # and reasoning as view_page()'s own identical one (round 22, missed
    # for this route until round 23), extended here since get_history()'s
    # return value (a list of HistoryEntry) carries no `path` field of its
    # own to read it from directly, unlike read_page()'s PageContent.
    # Best-effort, not required to succeed: entries[0] (HEAD, if any
    # history exists) or read_page() (the round-20 "live page, no history
    # yet" case, where entries is empty) are used purely to LOOK UP the
    # canonical path -- any failure here (a benign race with a concurrent
    # delete, say) just leaves `path` as the raw URL value, exactly the
    # pre-round-23 behavior, rather than failing this whole successful
    # history page over a cosmetic sidebar-highlight lookup.
    try:
        path = storage.get_version(path, entries[0].version).path if entries else storage.read_page(path).path
    # `PAGE_LEVEL_READ_ERRORS` extended with the two this best-effort lookup
    # additionally shrugs off (round 46) -- `VersionNotFoundError` (the
    # version named above can itself have vanished) and
    # `StorageMisconfiguredError` (a deployment failure here just leaves
    # `path` as the raw URL value, same as every other exception this
    # sub-lookup swallows; see the comment above for why that is fine here).
    except (*PAGE_LEVEL_READ_ERRORS, VersionNotFoundError, StorageMisconfiguredError):
        pass

    # "Delta spine": entries render newest-first (get_history's contract),
    # so index 0 is always HEAD. Fading opacity with distance from HEAD
    # (capped at 0.5, applied only to the row's decorative dot marker --
    # see wiki.css's `.delta-node::before` comment for why it's not on
    # the row's real text) visualizes the actual reverse-delta storage
    # model underneath -- HEAD is the one full copy, everything behind it
    # is progressively "further from the whole picture".
    rows = [
        {
            "fade": f"{min(i * 0.09, 0.5):.2f}",
            "head": i == 0,
            "version": e.version,
            "author": e.author,
            "date": e.date,
            "message": e.message,
        }
        for i, e in enumerate(entries[:shown])
    ]

    listed = [row["version"] for row in rows]
    checked = (a, b) if a in listed and b in listed else (listed[1], listed[0]) if len(listed) > 1 else ("", "")

    diff = None
    if a and b:
        try:
            # `.diff` -- `diff_versions()` returns a `Diff` (path + diff
            # text), not a bare `str`, as of round 42 (see that dataclass's
            # own docstring, storage/base.py) -- this view already has its
            # own canonical `path` from `get_history()` above, so only the
            # diff text half is needed here.
            diff_text = storage.diff_versions(path, a, b).diff
            diff = {"a": a, "b": b, "pieces": _diff_pieces(diff_text) if diff_text else [], "error": None}
        except (
            PageNotFoundError,
            VersionNotFoundError,
            StorageCorruptionError,
            StorageAccessError,
            StorageMisconfiguredError,
        ) as exc:
            # A sub-section of an otherwise-successful history page, so a
            # full error page here would be wrong — show it in place.
            # StorageCorruptionError added in round 8: this diff_versions()
            # call was the other place a corrupted .srcs file used to leak
            # raw JSON out of this HTML view instead of degrading in place
            # like every other failure mode this sub-section already
            # handles. StorageAccessError added in round 12 for the same
            # reason -- found never imported into this file at all.
            # StorageMisconfiguredError added in round 13: diff_versions()
            # -> _normalize_rel_path() -> _check_root_is_usable() can raise
            # it too (WIKI_ROOT going unusable mid-request, after the
            # main get_history() call above already succeeded), and this
            # except clause was the one place in this sub-section that
            # never caught it despite catching every sibling storage
            # exception. PageNotFoundError added in round 20: diff_versions()
            # independently re-checks the page's history existence with no
            # lock held across the earlier get_history() call above -- if
            # the .srcs file is removed in the window between those two
            # calls (a concurrent delete, or an out-of-band filesystem
            # event on a Dropbox/JuiceFS-synced root -- this storage
            # layer's own docstrings repeatedly treat that as real and
            # expected), diff_versions() raises PageNotFoundError, which
            # used to propagate straight past this except tuple to the
            # app-wide JSON handler -- the same "HTML shell, not raw JSON"
            # gap _version_or_error_page() already closes for
            # its own, near-identical get_version() call; this diff
            # sub-section was the one place it was missed.
            diff = {"a": a, "b": b, "pieces": [], "error": str(exc)}

    return html_response(
        "history.html",
        title=f"History: {markup.page_name(path)}",
        path=path,
        entries=rows,
        # The two radio buttons that start out checked: the pair being compared,
        # else the newest version against the one before it.
        a=checked[0],
        b=checked[1],
        count=shown,
        page_size=HISTORY_PAGE_SIZE,
        older=max(len(entries) - shown, 0),
        diff=diff,
        sidebar=_sidebar_model(storage, path),
    )


@router.get("/wiki/{path:path}/versions/{version:version}")
def version_view(path: str, version: str) -> RedirectResponse:
    """The address an old version had before `?action=recall&rev=`."""
    url = markup.page_url(markup.page_path_from_url(path))
    return RedirectResponse(f"{url}?action=recall&rev={version}", status_code=307)


# -- bare page view -------------------------------------------------------------


@router.get("/wiki/{path:path}")
def view_page(  # noqa: C901 -- one branch per storage error, plus the old-address redirect
    request: Request,
    path: str,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    settings: Annotated[Settings, Depends(get_settings)],
    # MoniWiki's addresses: `?action=recall&rev=1.3` is the page as version 1.3
    # had it, and `?action=raw` is the source, of `rev` or of the live page.
    # `?action=diff&rev=1.2&rev2=1.3` is version 1.3, or the live page without
    # `rev2`, with what changed since 1.2 marked in it.
    action: str = "",
    rev: str = "",
    rev2: str = "",
    # "Also compute this page's backlinks and render them into the panel."
    # PRESENCE is the whole signal -- `?backlinks`, `?backlinks=`,
    # `?backlinks=1` and `?backlinks=yes-please` all mean the same thing, and
    # nothing here inspects the value.
    #
    # `str | None`, NOT `bool`, and this is the one decision in this
    # signature that is not a matter of taste. FastAPI/Pydantic validates a
    # declared `bool` BEFORE this function's body runs, so a valueless
    # `?backlinks` -- the spelling a human types, and the one a hand-written
    # `<a href>` is most likely to carry -- fails validation and comes back
    # as the app-wide handler's bare JSON 422: no shell, no sidebar, no
    # navigation, on the most-hit HTML route in the app. Round 18 shipped
    # exactly that defect with `depth` and had to come back for it. Presence
    # is the signal; anything else in the value is IGNORED rather than
    # refused, because there is no reader-facing question a 422 here would
    # be answering.
    backlinks: str | None = None,
) -> Response:
    if path.endswith(".md") and not (url := markup.page_url(path)).endswith(".md"):
        # An address from before the URLs dropped `.md`, or a relative `[x](Page.md)`.
        return RedirectResponse(f"{url}?{request.url.query}" if request.url.query else url, status_code=307)
    if ".md/versions/" not in path:  # else a malformed version, explained below
        path = markup.page_path_from_url(path)
    before = _version_or_error_page(storage, path, rev) if action == "diff" and rev else None
    if isinstance(before, HTMLResponse):
        return before
    shown = rev2 if before else rev
    try:
        page = _version_or_error_page(storage, path, shown) if shown else storage.read_page(path)
    except PageNotFoundError:
        return html_response(
            "missing_page.html",
            status_code=404,
            title=markup.page_name(path),
            path=path,
            sidebar=_sidebar_model(storage, path),
        )
    except InvalidPagePathError as exc:
        # `_clarify_error_for_malformed_version()` (routers/pages.py,
        # round 36) is `NoReturn` -- always raises, either `exc` itself
        # unchanged or a clearer replacement when this path looks like a
        # malformed `.../versions/{version}` request that fell through
        # the dedicated, strictly-typed version route above. Caught here
        # (unlike the JSON API, which lets it propagate to the app-wide
        # handler) since this route builds its own HTML error response
        # inline rather than relying on a global exception handler.
        try:
            _clarify_error_for_malformed_version(path, exc)
        except InvalidPagePathError as clarified:
            exc = clarified
        return error_response(400, str(exc), sidebar=_sidebar_model(storage))
    except PageEncodingError as exc:
        return error_response(422, str(exc), sidebar=_sidebar_model(storage, path))
    except StorageMisconfiguredError as exc:
        # Same reasoning again -- found auditing this in round 10, missed
        # across all 8 routes in this file. No `sidebar=` -- see
        # list_pages_view's identical fix for why.
        return error_response(500, str(exc))
    except StorageAccessError as exc:
        # Same reasoning as edit_page_view's identical fix -- found
        # auditing this in round 12: never imported into this file at all.
        return error_response(500, str(exc), sidebar=_sidebar_model(storage, path))

    if isinstance(page, HTMLResponse):
        return page

    # Reassigned to the CANONICAL path `page` itself already carries, not
    # the raw URL parameter -- found auditing this in round 22. Since
    # round 21, storage.read_page() returns the RESOLVED, canonical
    # identity for a page reached through an internal-alias symlink (e.g.
    # `root/mirror.md -> root/notes/foo.md`, both inside root --
    # storage/local.py's own module docstring treats this as an ordinary,
    # supported scenario). Every URL/identity built from `path` BELOW this
    # point -- the sidebar's active-highlight, the "Edit"/"History"/"Local
    # graph" links, get_backlinks()'s own argument -- used to keep using
    # the raw alias text the client actually typed, even though this
    # route's own read already succeeded via the alias and knows the real
    # name. Two concrete, silent breakages this caused: (1) the "Local
    # graph" link (`/graph-page?focus={path}`) used the alias name, but
    # graph_view()'s `focus` only ever matches `graph.nodes`/
    # `graph.unresolved` -- built from list_page_paths(), which (per round
    # 21's own list_page_paths() companion fix) never lists an internal
    # alias, only its canonical target -- so `focus` silently failed to
    # match and fell back to the full, unscoped wiki graph with no error;
    # (2) the sidebar's `current_path == path` active-highlight comparison
    # in the sidebar_tree macro could never match either, for the
    # identical reason -- the sidebar tree is built from the same
    # list_page_paths() call. A working page view whose own "Local graph"
    # feature and nav highlight silently do nothing, with zero indication
    # anything went wrong.
    path = page.path
    old = bool(shown) and not _is_current_version(storage, page)
    title = f"{markup.page_name(path)} @ {version_label(page.version)}" if old else markup.page_name(path)
    if before:
        title = f"{markup.page_name(path)}: {version_label(before.version)} → {version_label(page.version)}"

    if action == "raw":
        return html_response(
            "version.html",
            title=title,
            path=path,
            old=old,
            version=page.version,
            author=page.author,
            date=page.date,
            message=page.message,
            content=page.content,
            sidebar=_sidebar_model(storage, path),
        )

    # list_page_paths()/get_backlinks() below are a SECOND pair of storage
    # calls, made after read_page() (above) already succeeded -- and
    # StorageMisconfiguredError isn't only raised from the very first
    # storage call a request makes; WIKI_ROOT can become unusable at any
    # point (a network/FUSE-mounted root unmounting mid-request, a
    # permission change race). Left unguarded, either of these used to
    # propagate straight past this route's own try/except above (which
    # only wraps read_page()) to the app-wide raw-JSON 500 handler,
    # instead of the styled error page every other
    # StorageMisconfiguredError case in this file already gets (found
    # auditing this in round 13). No `sidebar=` -- see list_pages_view's
    # identical fix above for why (building it would hit the same failure).
    try:
        known_paths = storage.list_page_paths()
        # `storage.alias_index()` is a THUNK -- constructing it reads
        # nothing. The wiki-wide frontmatter scan behind it happens only if
        # some `[[link]]` on this page fails to resolve by filename, which
        # is what keeps the frontmatter-`aliases:` support (docs/SPEC.md
        # §8) off the cost of the most-hit route in the app. See
        # `markup.AliasIndex`.
        alias_index, assets = storage.alias_index(), asset_paths(storage)
        # A diff compares the macro calls: both versions would show today's wiki.
        wiki = None if before else Wiki(storage, path, load(settings.plugin_dir))
        rendered = [
            render.render_page_html(
                markup.split_frontmatter(version.content)[1],
                known_paths,
                embed=render.embed_context(embed_source(storage), MAX_EMBED_EXPANSIONS, wiki),
                alias_index=alias_index,
                asset_paths=assets,
            )
            for version in (page, before)
            if version
        ]
        content_html = page_html = rendered[0]
        diff = diff_rendered(rendered[1], page_html) if before else None
        if diff:
            content_html = diff.html
        # The wiki-wide scan, and it now happens only when the reader asked
        # for it. Measured on the real 113-page vault (round 56, min-of-9):
        # this single call was 80.6-96.7% of this route's wall clock --
        # 287.2 -> 55.6 ms on the largest page (92 KB), 364.8 -> 20.1 ms on
        # the median one, and 297.0 -> 9.8 ms on a page whose body is EMPTY,
        # which is the shape of the problem: the cost had nothing to do with
        # the page being viewed.
        #
        # It is markup CPU, not I/O. Of one 240.4 ms call on that empty page,
        # reading all 112 other pages' bytes was 3.5 ms (1.4%);
        # `extract_wikilinks()` over them was 202.8 ms (84.3%). So the "a
        # scan is cheap, disks are fast" reading of docs/SPEC.md §4.1 was
        # true about the reading and wrong about the parsing.
        #
        # And it was undoing the line two above it. `storage.alias_index()`
        # is a thunk precisely so the wiki-wide frontmatter scan behind
        # `aliases:` (SPEC §8) stays off this route -- measured, the render
        # forces it 0 times on the largest, median and empty pages, while
        # this call forced it on 18 of 20 pages. Not by being unconditional:
        # the thunk fires when some `[[link]]` fails to resolve by filename,
        # and a scan of 112 OTHER pages' links makes that near-certain where
        # one page's own links rarely do. The scan multiplies the very
        # probability the thunk exists to keep at zero.
        #
        # `None`, not `[]`: view_page.html has to tell "not computed" (render
        # the closed panel plus the script and the no-JS link) from "computed
        # and empty" (render "No backlinks."). `[]` would collapse those into
        # the same markup and quietly tell every reader a page has no
        # backlinks. SPEC §4.1 carries the curve and the page-count trigger.
        backlinks_result = storage.get_backlinks(path) if backlinks is not None else None
    except render.EmbedExpansionsExhausted:
        # An error page, not a partial render -- the same choice
        # `_embed_source_body` makes when it RAISES rather than rendering a
        # notice, one layer up. A notice per un-expanded embed would need the
        # renderer to keep going, which is the cost this cap exists to refuse;
        # and a page silently missing every embed past the cap is the "reads
        # as success, is not" shape that comment rejects. 422, matching this
        # route's own PageEncodingError branch above: the request is fine, the
        # page's content is what cannot be processed. The reader is told the
        # number, because the only person who can fix it is whoever wrote the
        # transclusions.
        return error_response(
            422,
            f"This page expands more than {MAX_EMBED_EXPANSIONS} transclusions "
            "(`![[...]]` embeds, counted through every level of nesting) and was not rendered. "
            "Reduce the number of embeds, or the number of embeds on the pages it embeds.",
            sidebar=_sidebar_model(storage, path),
        )
    except (StorageMisconfiguredError, StorageAccessError) as exc:
        # StorageAccessError added in round 19: list_page_paths() (called
        # both directly above and transitively via get_backlinks()) can
        # raise it (round 18) on a single OTHER page's permission blip
        # mid-scan, not just from a misconfigured root -- this block's
        # own StorageMisconfiguredError catch (added round 13) was never
        # extended to it.
        #
        # Round 56 narrowed WHEN that reaches a reader, deliberately. A blip
        # on some other page used to fail the ARTICLE, because get_backlinks()
        # ran on every view; now it only fails a view that asked for the
        # panel (`?backlinks`). A reader who just wants to read the page gets
        # the page. That is the right trade for a secondary rail panel and it
        # IS a behaviour change, recorded in docs/SPEC.md §4.1 -- the article
        # no longer inherits the failure modes of a wiki-wide scan it does
        # not need. list_page_paths() above still runs unconditionally, so a
        # genuinely unusable root still fails the whole view here.
        return error_response(500, str(exc))

    return html_response(
        "view_page.html",
        title=title,
        path=path,
        old=old,
        version=page.version,
        author=page.author,
        date=page.date,
        message=page.message,
        content_html=content_html,
        before=before.version if before else None,
        # None when the two are too large to compare.
        changed=diff.changed if diff else None,
        toc_items=_toc_items(page_html),
        backlinks=backlinks_result,
        query=request.url.query,
        # Only pages that actually contain math pay for loading KaTeX (a
        # CDN round-trip from the viewer's browser, not this server -- see
        # templates/katex_head.html for why that's an accepted, scoped
        # exception rather than a silent violation of the "no external
        # services" principle). Detected by the CSS class mistune's own
        # math plugin renders math spans/divs with, not by re-scanning raw
        # markdown.
        needs_katex='class="math"' in content_html,
        # Same per-page gate as KaTeX above, and for a sharper reason: the
        # vendored mermaid bundle is 3.5 MB, ~9x cytoscape and by far the
        # heaviest asset this app can send a browser. Detected by the exact
        # opening tag render.py's own renderer emits (a shared constant, not
        # a repeated literal -- see MERMAID_BLOCK_MARKER's comment for why,
        # and for why page content cannot forge it).
        needs_mermaid=render.MERMAID_BLOCK_MARKER in content_html,
        # Third gate, same shape as the two above. What it gates is
        # everything view_page.html puts inside `{% if needs_office %}`: a
        # `<dialog>`, office_preview.js, and -- since office.css moved out of
        # wiki.css, see that file's own header -- a stylesheet BIGGER than
        # the script, and now the ONLY stylesheet this app still inlines
        # (round 56 moved wiki.css to `/static/wiki.css` and a `<link>`; that
        # took away the "every page pays" comparison this gate was first
        # argued from, and left the gate standing on its own footing -- a
        # page emits what it uses). The BYTES are deliberately not restated
        # here any more.
        # They were, and the copy went stale inside the round that measured
        # it: this line read "97,568 bytes of block for 52,482 of CSS,
        # 44,620 of JS and 466 of markup" while `wc -c` on
        # templates/js/office_preview.js reported 48,425 (2026-08-27). The
        # same three numbers were written into view_page.html's comment on
        # the block itself, and a number kept in two files is re-measured in
        # one. They live in that one now -- beside the assets that are
        # actually inlined, with `wc -c` named there as the way to check
        # them. Before any of that, this comment read "a
        # `<dialog>` and ~3 KB of inline script", which was true when the
        # script was 4 KB and the CSS was still global, and it was the
        # premise of the argument it then made: that the gate is kept even
        # though the saving is small, because "a page pays only for what it
        # uses" stops being a property anyone can rely on the first time it
        # is applied selectively. That argument never needed the number and
        # still stands; what rots is the size, so what has to stay true here
        # is the ENUMERATION and its ORDER -- the stylesheet is the largest
        # item under this flag and was the item the sentence omitted, and
        # neither of those facts needs re-measuring to stay written down.
        # Detected by the
        # exact opening tag render.py's Office branch emits (a shared
        # constant, not a repeated literal -- see MERMAID_BLOCK_MARKER's
        # comment, including why page content cannot forge it).
        needs_office=render.OFFICE_ATTACHMENT_MARKER in content_html,
        needs_fallback_h1=not _content_has_a_top_level_h1(page_html),
        sidebar=_sidebar_model(storage, path),
        toc=True,
    )


# -- tags + recent changes -----------------------------------------------------


@router.get("/tags/{tag:path}")
def tag_view(tag: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    # NFC-normalized to match markup.extract_tags()'s own normalization
    # (round 20) -- without this, a URL built from a page's tag in one
    # Unicode composition (e.g. an NFD-decomposed href copied out of a
    # differently-composed page's rendered HTML) would fail to match that
    # exact same tag on every OTHER page using a different, but visually
    # identical, composition -- see extract_tags()'s own docstring.
    tag = unicodedata.normalize("NFC", tag)
    # Found auditing this in round 29: every other `{path}`-shaped route
    # in this app (`/wiki/{path}`, `/pages/{path}`, `/assets/{path}`) is
    # normalized/validated through a storage-layer helper
    # (`_normalize_rel_path`/`resolve_readable_path`) that rejects an
    # empty segment with a 400 -- but `tag` is never used as a filesystem
    # path here (only an `extract_tags()` set-membership test and an
    # escaped/quoted href), so no such call ever naturally raises for it.
    # `GET /tags` (Starlette 307-redirects to `/tags/`) and `GET /tags//`
    # both used to silently 200 with a nonsensical `<h1>#</h1>` page and
    # "No pages tagged." body instead of the 400 every sibling empty-path
    # route in this codebase produces for the identical shape of input --
    # this app's own consistently-unified path-validation/error-handling
    # story, minus this one route. Checked explicitly here since there's
    # no exception to catch, matching every sibling route's "HTML shell,
    # not raw JSON" 400 shape (see InvalidPagePathError's own handling a
    # few routes up).
    if not tag:
        return error_response(400, "tag must not be empty", sidebar=_sidebar_model(storage))
    if "" in tag.split("/"):
        # Found auditing this in round 37: the `not tag` check right above
        # only ever catches a WHOLLY empty tag -- it does nothing for a
        # trailing ("/tags/realtag/"), leading, or embedded-double
        # ("/tags/real//tag") slash, since `{tag:path}` happily captures
        # those as literal tag text (`"realtag/"`, `"real//tag"`, ...)
        # rather than 404ing or collapsing them the way a plain `{path}`
        # segment would. Verified live: visiting a real, populated tag's own
        # URL with just a trailing slash appended silently renders the exact
        # same "No pages tagged." page a genuinely empty tag gets --
        # indistinguishable from the truth. A trailing slash is an easy
        # typo (a habit applied to nearly every other URL) and this app's
        # own graph-view tag-node click handler (templates/js/graph.js,
        # which builds a tag href by joining `/`-split segments back
        # together) is exactly the kind of place an off-by-one could
        # produce this same shape.
        #
        # Accepted trade-off, not an oversight: `_TAG_RE` (markup.py)
        # technically permits a page author to write `#foo//bar` or `#foo/`
        # and have `extract_tags()` hand back that exact literal string --
        # and this app DOES generate a working `/tags/foo//bar`-shaped link
        # for such a tag (`quote()`'s default `safe="/"` leaves the slashes
        # unescaped) -- so this check makes that one obscure, almost
        # certainly unintended tag shape unreachable via this route, in
        # exchange for finally being consistent with every sibling
        # `{path}`-shaped route's "empty segment -> 400" policy
        # (`_normalize_rel_path`, same reasoning the round-29 fix right
        # above already established for a wholly-empty tag) for the vastly
        # more common typo/off-by-one case.
        return error_response(
            400,
            "tag must not contain an empty ('//' or leading/trailing '/') segment",
            sidebar=_sidebar_model(storage),
        )
    try:
        page_paths = storage.list_page_paths()
    except (StorageMisconfiguredError, StorageAccessError) as exc:
        # Same "HTML shell, not raw JSON" reasoning as every other storage
        # exception this file catches -- found auditing this in round 10,
        # missed across all 8 routes in this file. No `sidebar=` -- see
        # list_pages_view's identical fix for why. StorageAccessError
        # added in round 19 -- list_page_paths() itself can raise it
        # (round 18) on a single page's permission blip mid-scan; this is
        # THIS call's own exception (a root-usability-adjacent failure
        # discovered while building the very list this route iterates),
        # distinct from the per-page except tuple in the loop below
        # (which already caught StorageAccessError since round 12, for a
        # DIFFERENT page's read_page() failing after this list was
        # already built).
        return error_response(500, str(exc))

    matches = []
    for p in page_paths:
        try:
            content = storage.read_page(p).content
        except StorageMisconfiguredError as exc:
            # A root-level failure, not a per-page one (unlike every
            # exception in the tuple below) -- WIKI_ROOT can become
            # unusable strictly AFTER the initial list_page_paths() call
            # above already succeeded (the identical race round 13 closed
            # for view_page()'s own later list_page_paths()/
            # get_backlinks() calls; this loop has a strictly LARGER
            # exposure window, since it's scanning every page in the
            # wiki, not just reading one). Silently skipping just this
            # one page the way the exceptions below do would be wrong
            # here: the failure isn't about this page, it's the whole
            # storage layer -- every remaining iteration would likely
            # fail the identical way, so bail out to the same styled
            # error page every other StorageMisconfiguredError case in
            # this file gets, instead of silently returning a partial,
            # misleadingly-incomplete tag index (found auditing this in
            # round 14; this was the one remaining call site in this file
            # that never caught this exception at all).
            return error_response(500, str(exc))
        except PAGE_LEVEL_READ_ERRORS:
            # Unlike the single-page routes above, this loop scans every
            # page in the wiki, so a page vanishing between
            # list_page_paths() and this read_page() call (deleted by a
            # concurrent request -- there's no lock across the two calls)
            # shouldn't blow up the whole tag index. Silently drop it from
            # the results instead: it's not tagged with anything anymore
            # from the reader's point of view, same as if list_page_paths()
            # had simply run a moment later. InvalidPagePathError is
            # included defensively -- list_page_paths() should only ever
            # hand back already-validated paths -- rather than because a
            # concrete way to trigger it here is known. PageEncodingError is
            # a real, reachable case here though: a non-UTF-8 .md file can't
            # be scanned for tags, so it just doesn't contribute any (same
            # as get_backlinks()/get_link_graph() already treat this).
            # StorageAccessError (added round 12, found never imported into
            # this file at all) is the most important one to include here,
            # not just the most consistent: without it, one page in a
            # permission-denied subtree used to take down the ENTIRE tag
            # index for the whole wiki with an uncaught exception, instead
            # of this loop's whole point -- skip the one bad page, keep
            # going for everything else.
            #
            # `PAGE_LEVEL_READ_ERRORS` (round 46), not this file's own literal
            # tuple: the hand-rolled version above was missing
            # StorageCorruptionError -- dormant today (read_page() cannot
            # currently raise it), but the exact "one call site updated, a
            # sibling one left behind" drift the shared constant exists to
            # rule out, found auditing this alongside `alias_index()` and
            # `_embed_source_for_scan()`, the two call sites the constant was
            # introduced for.
            continue
        if tag in markup.extract_tags(content):
            matches.append(p)
    return html_response(
        "tag.html",
        title=f"#{tag}",
        tag=tag,
        matches=sorted(matches),
        sidebar=_sidebar_model(storage),
    )


@router.get("/recent-changes-page")
def recent_changes_view(storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    try:
        changes = storage.get_recent_changes(limit=100)
    except (StorageMisconfiguredError, StorageAccessError) as exc:
        # Same "HTML shell, not raw JSON" reasoning as every other storage
        # exception this file catches -- found auditing this in round 10,
        # missed across all 8 routes in this file. No `sidebar=` -- see
        # list_pages_view's identical fix for why. StorageAccessError
        # added in round 19 -- get_recent_changes() -> list_pages() ->
        # list_page_paths() can raise it (round 18) on a single page's
        # permission blip mid-scan.
        return error_response(500, str(exc))
    return html_response(
        "recent_changes.html",
        title="Recent changes",
        changes=changes,
        sidebar=_sidebar_model(storage),
    )


#: The HTML search page's result ceiling, named once because it is read
#: twice: `storage.search(q, limit=...)` and the `truncated` flag the
#: template turns into "(stopped at the limit -- there may be more)". Round
#: 50 found the number written out as a bare `100` in BOTH places, forty
#: lines apart -- so raising only the `search()` call left `truncated` as
#: `len(hits) >= 100`, true for every full-ish page of results and firing
#: the banner when nothing was cut, while raising only the flag stopped it
#: firing when everything was. Either edit is the natural one to make
#: alone, and the whole suite stayed green through both. `routers/wiki.py`
#: (the JSON half) already had the correct shape -- `limit=limit` and
#: `len(hits) >= limit` -- so this was the one copy that duplicated the
#: literal instead of reusing the value. Not shared with `storage.search`'s
#: own default of 20: that is a different number for a different caller.
_SEARCH_VIEW_LIMIT = 100


@router.get("/search-page")
def search_view(
    storage: Annotated[WikiStorage, Depends(get_storage)],
    q: str = "",
) -> HTMLResponse:
    """Full-text search for humans -- the browser half of `GET /search`.

    This screen is why `search()` lives on `WikiStorage` rather than in
    `mcp_server.py`, where it was first written: with it there, an AI agent
    could search a 100-page wiki and a person with a browser could not.

    `q` is a plain `str` with an empty default, NOT `Query(min_length=1)`
    the way the JSON endpoint declares it: arriving here with no query at
    all is the normal way to reach this page (the header's Search button,
    a bookmark), and answering that with a 422 error page instead of the
    search box would be absurd. The template renders the "type something"
    empty state for it. A blank query never reaches storage anyway --
    `search()` answers `[]` to one by contract.
    """
    try:
        hits = storage.search(q, limit=_SEARCH_VIEW_LIMIT) if q.strip() else []
        sidebar = _sidebar_model(storage)
    except (StorageMisconfiguredError, StorageAccessError) as exc:
        # Same "HTML shell, not raw JSON" handling every other route in
        # this file applies -- and the same StorageAccessError catch, which
        # search() can raise transitively via list_page_paths() on a single
        # unrelated page's permission blip mid-scan. No `sidebar=` here for
        # the same reason list_pages_view omits it: building one would hit
        # the identical failure.
        return error_response(500, str(exc))
    return html_response(
        "search.html",
        title=f"Search: {q}" if q else "Search",
        query=q,
        hits=hits,
        # `>=`, matching the JSON endpoint's own `truncated` -- scanning
        # STOPS at the limit, so a full result set means "there may be
        # more", not "there are exactly this many".
        truncated=len(hits) >= _SEARCH_VIEW_LIMIT,
        sidebar=sidebar,
    )


# -- link graph -----------------------------------------------------------------


def _local_graph_node_set(graph: LinkGraph, focus: str, depth: int) -> set[str]:
    """Server-side equivalent of templates/js/graph.js's `computeFocusSet()`
    -- an undirected N-hop BFS over `graph.edges` starting from `focus`.

    Needed so the graph's accessible fallback list can be scoped to the SAME
    local neighborhood the canvas is when `?focus=` is set, instead of always
    showing the entire wiki regardless (found auditing this in round 10):
    the canvas's own N-hop filtering happens entirely client-side, computed
    from `GRAPH_DATA` in the browser, so without a server-side equivalent
    the "keyboard-accessible equivalent" list had no way to know about it
    -- defeating the point of both the local-graph declutter feature and
    the accessible fallback for any keyboard/screen-reader user landing on
    a `?focus=` URL. Deliberately re-derives the BFS in Python rather than
    trying to share code with the JS version (no realistic way to do that
    across a server/client boundary here); kept in sync by hand -- same
    "a neighbor counts in both directions" logic as computeFocusSet.
    """
    adjacency: dict[str, set[str]] = {}
    for edge in graph.edges:
        adjacency.setdefault(edge.source, set()).add(edge.target)
        adjacency.setdefault(edge.target, set()).add(edge.source)
    visited = {focus}
    frontier = {focus}
    for _ in range(depth):
        next_frontier: set[str] = set()
        for node in frontier:
            for neighbor in adjacency.get(node, ()):
                if neighbor not in visited:
                    visited.add(neighbor)
                    next_frontier.add(neighbor)
        frontier = next_frontier
    return visited


def _graph_fallback_rows(graph: LinkGraph, local_node_set: set[str] | None) -> tuple[list, list, list]:
    """Rows for the graph's keyboard-accessible fallback list (see
    _macros.html's `graph_fallback` for what it's for and how graph.js keeps
    it in sync with the canvas).

    Every page/unresolved-target/tag in the WHOLE graph gets a row, with
    `hidden` set on the ones outside `local_node_set` -- NOT filtered out of
    the DOM entirely -- so graph.js's syncFallbackListVisibility() has a row
    to unhide when the user later widens the depth via the +/- buttons; a
    scoped-out row would leave it nothing to find.

    `local_node_set` is None for a full-wiki graph, in which case everything
    is in scope. Unresolved targets reuse `render.unresolved_page_href()` --
    the same href-normalization helper the wikilink/embed renderers use --
    rather than a third independent reimplementation of "how do I turn this
    into a /wiki/... URL" (see that function's own docstring on why a second
    copy of this logic, in the graph's client-side JS, already went stale
    once).
    """

    def in_local_scope(path: str) -> bool:
        return local_node_set is None or path in local_node_set

    pages = [{"path": p, "hidden": not in_local_scope(p)} for p in graph.nodes]
    unresolved = [
        {"target": u, "href": render.unresolved_page_href(u), "hidden": not in_local_scope(u)} for u in graph.unresolved
    ]
    # A tag is initially shown if at least one of ITS pages is in scope --
    # matches the ORIGINAL (pre-round-25) depth-only scoping this list
    # already applied to tags, preserved here as the correct static/no-JS
    # initial state; syncFallbackListVisibility() independently re-syncs it
    # against the canvas's own (additionally showTags-toggle-aware)
    # tag-visibility rule once JS runs, same as every other row here.
    tags = [
        {
            "tag": tag,
            "hidden": not any(tag in tags_ and in_local_scope(p) for p, tags_ in graph.page_tags.items()),
        }
        for tag in sorted({tag for tags_ in graph.page_tags.values() for tag in tags_})
    ]
    return pages, unresolved, tags


@router.get("/graph-page")
def graph_view(
    storage: Annotated[WikiStorage, Depends(get_storage)],
    focus: str | None = None,
    # `str | None`, not `int = 2` -- this originally shipped typed `int`,
    # the ONLY query param in this entire router that isn't a plain `str`
    # (every other one -- `a`, `b`, `focus`, `tag`, `path`, `version` --
    # is). FastAPI/Pydantic validates a declared `int` param BEFORE this
    # function body ever runs, entirely bypassing every one of this
    # file's own try/except StorageMisconfiguredError handlers (rounds 8/
    # 10/12/13 spent real effort making those exhaustive specifically so
    # every failure degrades to a styled error page instead of leaking
    # raw JSON) -- `?depth=abc` used to 422 with moziwiki/errors.py's
    # app-wide RequestValidationError handler's bare `{"detail": ...}`
    # JSON body, no shell/nav/styling at all, unlike every other
    # error path in this file (found auditing this in round 18).
    # Realistically reachable: this app's own UI never round-trips
    # `depth` through the URL bar (the +/- buttons only mutate client-
    # side JS state), so a stale/hand-edited/shared `/graph-page?...
    # &depth=...` link is the natural trigger, not a contrived one.
    # Parsed manually below instead, with the same lenient "clamp to a
    # sane value" philosophy this route already applies to an
    # OUT-OF-RANGE (but syntactically valid) depth, rather than adding a
    # brand-new hard-error path for a NOT-a-number one.
    depth: str | None = None,
) -> HTMLResponse:
    try:
        graph = storage.get_link_graph()
    except (StorageMisconfiguredError, StorageAccessError) as exc:
        # Same "HTML shell, not raw JSON" reasoning as every other storage
        # exception this file catches -- found auditing this in round 10,
        # missed across all 8 routes in this file. No `sidebar=` -- see
        # list_pages_view's identical fix for why. StorageAccessError
        # added in round 19 -- get_link_graph() -> list_page_paths() can
        # raise it (round 18) on a single page's permission blip mid-scan.
        return error_response(500, str(exc))
    # Composition-folded before the membership test -- `focus` is a raw
    # client-supplied query value that could be a different (but visually
    # identical) Unicode composition from the node id it names -- e.g.
    # NFD-decomposed vs. the NFC-composed name actually stored/returned on
    # a normalization-folding filesystem (this project's own macOS/APFS
    # dev target, and network/cloud-sync mounts). Every OTHER comparison
    # of this exact shape elsewhere in this codebase already NFC-
    # normalizes first (tag_view()'s incoming `tag` param a few dozen
    # lines above, get_backlinks()/get_link_graph()'s own internal
    # matching) -- this was the one remaining raw, un-normalized
    # comparison of that class (found auditing this in round 21). Without
    # it, a mismatched composition silently discarded the local-graph
    # scoping and fell back to the full wiki graph, with `focus=` still
    # visibly present in the URL and no error shown -- directly reachable
    # through this app's own UI, since view_page()'s "Local graph" link
    # (`/graph-page?focus={path}`) reuses the `path` straight from the
    # CURRENT request's URL.
    #
    # BOTH sides folded, not just the incoming one -- found auditing this
    # in round 47. Round 21 normalized only `focus`, on the assumption
    # that `graph.nodes` is always NFC; it isn't. `graph.nodes` is
    # list_page_paths()'s output, which hands back
    # `fs_path.relative_to(root)` verbatim with no Unicode normalization
    # anywhere (docs/SPEC.md's own rule: a resolved path is used exactly
    # as the filesystem gave it), so an NFD-composed filename is listed --
    # and linked from view_page() -- as NFD, and normalizing one side
    # merely moved the mismatch to the other direction. Exact match
    # first, the folded scan only as a fallback, and the as-stored
    # spelling is what `focus` keeps: `graph.edges`/`_local_graph_node_set`
    # and the fallback list's `data-node` ids are all in that same
    # composition, so an NFC-ified `focus` would match no edge either.
    if focus is not None:
        focus = unicodedata.normalize("NFC", focus)
        if focus and focus not in graph.nodes and focus not in graph.unresolved:
            focus = next(
                (node for node in (*graph.nodes, *graph.unresolved) if unicodedata.normalize("NFC", node) == focus),
                focus,
            )
    focus = focus if focus and (focus in graph.nodes or focus in graph.unresolved) else None
    try:
        parsed_depth = int(depth) if depth is not None else 2
    except ValueError:
        parsed_depth = 2
    clamped_depth = max(1, min(parsed_depth, 6))
    # None when there's no local-graph scope (fallback list shows
    # everything, same as the canvas showing everything); a set of exactly
    # the node ids the canvas's own computeFocusSet() would show otherwise
    # -- see _local_graph_node_set's docstring for why this needs its own
    # server-side BFS rather than just reusing the client JS's.
    local_node_set = _local_graph_node_set(graph, focus, clamped_depth) if focus is not None else None
    # Scoped to `local_node_set` when a focus/local graph is active -- found
    # auditing this in round 38: the canvas (via computeFocusSet()), the
    # accessible fallback list (via _local_graph_node_set()/in_local_scope()
    # above), and the "Local graph around X" banner were all
    # carefully scoped to the local neighborhood across many prior audit
    # rounds -- but this summary line was never included in that scoping,
    # so a user following a page's "Local graph" link (or a shared
    # `?focus=...&depth=...` URL) saw a canvas/list showing a handful of
    # nodes while the text directly above it claimed the WHOLE wiki's
    # page/link/unresolved counts, misleading about how large the
    # currently-displayed graph actually is. An edge only counts as
    # "within scope" when BOTH endpoints are (matching exactly what the
    # canvas itself draws -- see graph.js's own refreshVisibility(),
    # which hides an edge the moment either endpoint is hidden).
    if local_node_set is not None:
        pages_count = len(local_node_set & set(graph.nodes))
        unresolved_count = len(local_node_set & set(graph.unresolved))
        edges_count = sum(1 for e in graph.edges if e.source in local_node_set and e.target in local_node_set)
    else:
        pages_count = len(graph.nodes)
        unresolved_count = len(graph.unresolved)
        edges_count = len(graph.edges)
    graph_pages, graph_unresolved, graph_tags = _graph_fallback_rows(graph, local_node_set)
    return html_response(
        "graph.html",
        title="Graph",
        focus=focus,
        pages_count=pages_count,
        unresolved_count=unresolved_count,
        edges_count=edges_count,
        graph_pages=graph_pages,
        graph_unresolved=graph_unresolved,
        graph_tags=graph_tags,
        graph_data={
            "nodes": graph.nodes,
            "unresolved": graph.unresolved,
            "edges": [asdict(e) for e in graph.edges],
            "page_tags": graph.page_tags,
            "focus": focus,
            "depth": clamped_depth,
        },
        sidebar=_sidebar_model(storage),
    )
