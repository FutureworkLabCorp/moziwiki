"""Server-rendered HTML views — the 4 screens from docs/SPEC.md §5.3:
page list, page view, page edit, and history/diff. Plus a few small extras
that fall out of the same on-the-fly philosophy: a tag index, a
recent-changes page, and a link-graph view.

No template engine (see wiki_api/templates.py's docstring for why) and no
JS framework. This uses inline JavaScript in two places: the edit page's
Save button, which just `fetch()`s the existing `PUT /pages/{path}` JSON
API rather than duplicating write_page's logic behind a second, form-POST
code path (see `edit_page_view`); and the graph page (see `_GRAPH_SCRIPT`),
which drives a vendored Cytoscape.js (`wiki_api/static/vendor/`, see that
directory's README) rather than the hand-rolled SVG force layout this used
to be — the interactive feature set (zoom/pan, local/N-hop graph, tag
nodes, search-filter, orphan toggle, force sliders) isn't worth
hand-rolling, but the "no persisted index, compute on the fly" philosophy
(docs/SPEC.md §4) still applies to the *data* (storage.get_link_graph) —
only the rendering gained a dependency, not the data model.

Route registration order matters here exactly the way it does in
routers/pages.py (see that file's module docstring): `/edit` and
`/history` are literal suffixes a valid `*.md` page path can never end
with, so — like `/history`/`/diff` in pages.py — they're safe by
construction as long as they're declared before the bare view route below.
`/versions/{version:version}` reuses the same custom "version" path
converter both this module and pages.py register — each imports
`wiki_api.converters` directly (see that module's docstring for why it was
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
from html import escape
from html.parser import HTMLParser
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse

from wiki_api import (
    converters,  # noqa: F401 -- imported for its registration side-effect, not used by name
    markup,
    render,
)
from wiki_api.dependencies import get_storage
from wiki_api.routers.pages import _clarify_error_for_malformed_version
from wiki_api.storage.base import LinkGraph, WikiStorage
from wiki_api.storage.exceptions import (
    InvalidPagePathError,
    PageEncodingError,
    PageNotFoundError,
    StorageAccessError,
    StorageCorruptionError,
    StorageMisconfiguredError,
    VersionNotFoundError,
)
from wiki_api.templates import KATEX_HEAD, error_page, json_for_script, page_shell, version_badge

router = APIRouter(include_in_schema=False)


def _page_link(path: str) -> str:
    return f'<a href="/wiki/{quote(path)}">{escape(path)}</a>'


def _format_date(date: str) -> str:
    """Trims an ISO-8601 timestamp, as SimpleRCS's engine records it (e.g.
    "2026-08-04T18:10:20.442418"), down to minute precision for display --
    microseconds are noise no reader needs here. Falls back to the raw
    string unchanged if it doesn't look like that shape, rather than risk
    mangling a format this module doesn't own."""
    if len(date) >= 16 and date[10] == "T":
        return date[:16].replace("T", " ")
    return date


def _meta_text(author: str, date: str, message: str = "") -> str:
    # `author`/`date` both empty -- storage/local.py's own established
    # "live file present, no history yet" shape (a page's `.md` file
    # placed directly on disk, bypassing write_page() entirely -- see
    # that module's own module docstring, an explicitly first-class
    # scenario, not a contrived one) OR a corrupted HEAD entry `_head_meta()`
    # deliberately degrades to look the same (see that method's own
    # "Degrading to 'unknown metadata' here instead... means a corrupted
    # page instead reads with an empty version/ETag/author/date --
    # matching this API's own existing 'live file present, no history
    # yet' shape" comment). `_head_meta()` returns EITHER a full dict or
    # `{}` -- never a partial one -- so `author`/`date`/`message` are
    # always empty TOGETHER for this state, never independently. Found
    # auditing this in round 43: before this fix, this rendered as a
    # bare, confusing `<span class="meta"> · </span>` -- both fields
    # empty, joined by the separator with nothing readable on either
    # side -- on every wiki-wide listing screen (list_pages_view/
    # recent_changes_view) and the page's own header (view_page), instead
    # of explaining what's actually going on.
    if not author and not date:
        return '<span class="meta">no history recorded yet</span>'
    suffix = f" — {escape(message)}" if message else ""
    return f'<span class="meta">{escape(author)} · {escape(_format_date(date))}{suffix}</span>'


def _doc_header(path: str, *, badge: str = "") -> str:
    return f'<div class="doc-header"><span class="doc-path">{escape(path)}</span>{badge}</div>'


def _render_diff_lines(diff_text: str) -> str:
    """Colorizes a unified diff line by line (`+`/`-`/`@@`), escaping each
    line individually rather than the whole blob first — same result,
    but keeps the "which line gets which class" logic working on plain
    text instead of having to reason about it post-escaping.

    Joining is NOT a uniform `"\\n".join(...)` -- .diff-add/.diff-del/
    .diff-hunk (templates.py) are `display: block` (needed so their
    background tint spans the full row width, not just the text itself),
    and a block-level element already starts its own new line in the flow
    on both sides, with no whitespace needed around it -- so an explicit
    "\\n" text node placed right after one of these spans' closing tag is
    a SEPARATE, ADDITIONAL line break `white-space: pre` (templates.py's
    `<pre>`) faithfully renders as its own visible blank row, on top of
    the one the span's own block layout already produced. Before this
    fix, EVERY colored line (every hunk header, every added/removed line
    -- i.e. essentially every line that matters in a diff) got a spurious
    blank row directly underneath it, turning a multi-line change into a
    sparse, double-spaced list that reads as broken and obscures which
    lines belong together (found auditing this in round 15, confirmed by
    measuring real DOM row positions in a browser). An explicit "\\n" is
    only needed between two PLAIN (non-block) lines -- e.g. two adjacent
    unchanged context lines -- which have no block box of their own to
    supply that break.
    """
    lines = diff_text.splitlines()
    pieces: list[str] = []
    prev_was_block = False
    for i, line in enumerate(lines):
        escaped = escape(line)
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
            piece, is_block = escaped, False
        elif line.startswith("+"):
            piece, is_block = f'<span class="diff-add">{escaped}</span>', True
        elif line.startswith("-"):
            piece, is_block = f'<span class="diff-del">{escaped}</span>', True
        elif line.startswith("@@"):
            piece, is_block = f'<span class="diff-hunk">{escaped}</span>', True
        else:
            piece, is_block = escaped, False

        if pieces and not prev_was_block and not is_block:
            pieces.append("\n")
        pieces.append(piece)
        prev_was_block = is_block
    return "".join(pieces)


# -- shell chrome: left page-tree nav + right "on this page" TOC --------------
#
# The other AxFlow/Nextra structural piece this project's screens borrow
# (see templates.py's module docstring for the color/font side of that same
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


def _render_sidebar_tree(node: dict, current_path: str | None) -> str:
    """Folders render as native `<details open>` (zero JS, same collapse
    affordance the callout plugin already uses) so nested pages don't need
    a click-handler to reveal; `open` by default keeps every page reachable
    even before any JS-free interaction, at the cost of a long list for a
    very deep/wide wiki -- acceptable at the page counts this app targets
    (§6 of docs/SPEC.md)."""
    parts = []
    for key in sorted(k for k in node if k != ""):
        parts.append(
            f"<li><details open><summary>{escape(key)}</summary>"
            f"{_render_sidebar_tree(node[key], current_path)}</details></li>"
        )
    for path in sorted(node[""]):
        label = escape(path.rsplit("/", 1)[-1])
        # `aria-current="page"` alongside the `active` CSS class -- found
        # auditing this in round 44. The `active` class is CSS-only (its
        # visual highlight, templates.py, means nothing to assistive
        # tech), so a screen-reader user browsing this sidebar had no way
        # to tell which link -- if any -- was the page they were already
        # on, unlike a sighted user glancing at the highlighted row. This
        # is the standard WAI-ARIA way to expose that same "you are here"
        # state (https://www.w3.org/TR/wai-aria-1.1/#aria-current):
        # `aria-current="page"` marks the link representing the current
        # page within a set of navigation links.
        active = ' class="active" aria-current="page"' if path == current_path else ""
        parts.append(f'<li><a{active} href="/wiki/{quote(path)}">{label}</a></li>')
    return f'<ul class="sidebar-tree">{"".join(parts)}</ul>'


def _sidebar_html(storage: WikiStorage, current_path: str | None = None) -> str:
    """Persistent left nav (templates.page_shell's `sidebar` param), shown
    on every screen -- `current_path` highlights the page being viewed, if
    any (screens with no single "current" page, e.g. the tag index, just
    pass None)."""
    # NFC-normalized here, once, rather than at every `path == current_path`
    # comparison inside _render_sidebar_tree() -- `current_path` is the
    # raw route parameter straight from the incoming request URL
    # (threaded through unchanged from view_page(path)/edit_page_view(path)/
    # history_view(path)/etc.), while `paths` (and therefore each `path`
    # compared against it below) is always the canonical, as-stored
    # composition from list_page_paths(). A normalization-folding
    # filesystem (this project's own macOS/APFS dev target, and network/
    # cloud-sync mounts) can serve the identical file successfully under
    # two different-but-canonically-equivalent Unicode compositions, so
    # read_page() (called by view_page()) can succeed with a normal 200
    # via the filesystem's own folding lookup while this raw `==` still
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
        # a full error_page() instead -- but if WIKI_ROOT becomes unusable
        # only *after* that first call already succeeded (a network/FUSE-
        # mounted root unmounting mid-request, a permission change race),
        # every one of those routes' LATER calls into this function --
        # most visibly the final `sidebar=_sidebar_html(...)` in each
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
        return '<div class="sidebar-section-label">Pages</div><p class="empty-state">Unable to load the page list.</p>'
    if not paths:
        return '<div class="sidebar-section-label">Pages</div><p class="empty-state">No pages yet.</p>'
    tree = _sidebar_page_tree(paths)
    return f'<div class="sidebar-section-label">Pages ({len(paths)})</div>{_render_sidebar_tree(tree, current_path)}'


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
    -- used by `view_page()`'s `fallback_h1` logic below.

    Found auditing this in round 38: a level-1 heading nested inside a
    blockquote or callout (e.g. `"> # Nested Title"`) renders as a real
    `<h1 id="...">` too, via render.py's `_make_heading_id_hook` -- so the
    naive `"<h1" in content_html` substring check `fallback_h1` used to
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
            class_attr = next((value for name, value in attrs if name == "class"), "") or ""
            return "callout" in class_attr.split()
        return False


def _content_has_a_top_level_h1(content_html: str) -> bool:
    parser = _ContainerAwareH1Finder()
    parser.feed(content_html)
    return parser.found_top_level_h1


def _toc_html(content_html: str) -> str:
    """Right-side "on this page" nav for view_page, built by scanning the
    already-rendered HTML for h2/h3 ids rather than adding a second
    traversal in render.py -- the ids markup/render.py assigns
    (`markup.unique_id`, shared with block references, see render.py) are
    already sitting right there in the output. h1 (the page's own title,
    already shown as the article heading) is skipped, matching Nextra's own
    on-this-page convention of starting at h2. Inner markup (e.g. a
    wikilink inside a heading) is stripped to plain text, not preserved --
    nesting an `<a>` inside this TOC's own `<a href="#...">` would be
    invalid HTML, and text-only entries are the point of a TOC anyway."""
    items = []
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
        css_class = ' class="toc-h3"' if level == "3" else ""
        # quote(), not a bare f-string interpolation: every other place in
        # this file that builds an href does the same (_page_link,
        # _sidebar_html's tree, etc.) -- heading_id is currently always a
        # slug-safe [A-Za-z0-9_-] string (render.py's slugify_heading only
        # allows word/hyphen characters into an id), so this is defense in
        # depth rather than a fix for a live hole: nothing today can get a
        # quote or "<" into heading_id, but the local guarantee shouldn't
        # depend on that staying true in a render.py this file doesn't own.
        items.append(f'<li{css_class}><a href="#{quote(heading_id)}">{text}</a></li>')
    if not items:
        return ""
    return f'<div class="page-toc"><h2>On this page</h2><ul class="toc-list">{"".join(items)}</ul></div>'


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
        # other handlers): _sidebar_html(storage) itself calls
        # list_page_paths(), which is exactly what would raise this same
        # exception again -- the degrade-to-no-sidebar path error_page()
        # already supports for exactly this "storage itself is unusable"
        # case. StorageAccessError added in round 19 -- list_pages() calls
        # list_page_paths() first, which can raise it (round 18) on a
        # single page's permission blip mid-scan; this was the one
        # remaining call site never given the same treatment as
        # _sidebar_html's own identical fix.
        return HTMLResponse(error_page(500, str(exc)), status_code=500)
    items = "".join(
        f"<li>{version_badge(p.version)} {_page_link(p.path)} {_meta_text(p.author, p.date)}</li>"
        for p in sorted(pages, key=lambda p: p.path)
    )
    empty = '<li class="empty-state">No pages yet — create the first one below.</li>'
    new_page_path = _unused_new_page_path({p.path for p in pages})
    body = f"""
<h1>All pages ({len(pages)})</h1>
<p><a class="button" href="/wiki/{quote(new_page_path)}/edit">New page</a></p>
<ul class="page-list">{items or empty}</ul>
"""
    return HTMLResponse(page_shell("Wiki", body, sidebar=_sidebar_html(storage)))


# -- suffixed routes: must come before the bare "/wiki/{path:path}" view below --


@router.get("/wiki/{path:path}/edit")
def edit_page_view(path: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    # `version`, alongside `content` -- found auditing this in round 31:
    # this was the ONLY thing `storage.read_page()`'s return value was
    # ever used for below (`content`), even though `page.version` was
    # sitting right there. Threaded through to the client below
    # specifically so `saveWikiPage()` can send it back as `If-Match` --
    # see that script's own comment for why this browser UI was the ONE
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
        # Same reasoning as history_view/version_view/view_page's own
        # InvalidPagePathError handling below: left uncaught, this falls
        # through to the app-wide JSON handler in wiki_api/errors.py (400,
        # correct for the JSON API) and dumps raw application/json into
        # this HTML view instead of the wiki UI shell.
        return HTMLResponse(error_page(400, str(exc), sidebar=_sidebar_html(storage)), status_code=400)
    except PageEncodingError as exc:
        # A page whose on-disk .md file isn't valid UTF-8 text -- same "HTML
        # shell, not raw JSON" reasoning as InvalidPagePathError above. There's
        # nothing sensible to prefill the editor with, so this is a full
        # error page rather than an empty textarea (which would look like
        # "new page" and risk silently overwriting the undecodable content).
        return HTMLResponse(error_page(422, str(exc), sidebar=_sidebar_html(storage)), status_code=422)
    except StorageMisconfiguredError as exc:
        # Same reasoning again -- found auditing this in round 10, missed
        # across all 8 routes in this file. No `sidebar=` -- see
        # list_pages_view's identical fix for why.
        return HTMLResponse(error_page(500, str(exc)), status_code=500)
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
        return HTMLResponse(error_page(500, str(exc), sidebar=_sidebar_html(storage)), status_code=500)

    # templates.json_for_script (not json.dumps, and not an f-string
    # interpolation) is what makes this safe: `path` only has to avoid
    # control characters and a `.md` suffix to pass page-path validation
    # (see LocalFileStorage._normalize_rel_path) -- quotes, backslashes,
    # and `</script>` are all legal in a page path, so anything less than
    # json_for_script's escaping is a script-injection bug (see its
    # docstring -- this exact spot is the one that had it).
    path_js = json_for_script(path)
    # `None` (not omitted, not `""`) serializes to JS `null` -- distinct
    # from the real, legitimate `""` version a live-but-no-history-yet
    # page has (this API's own documented ETag value for that case) --
    # `saveWikiPage()` below branches on `=== null` specifically, not on
    # falsiness, so it can't confuse "no page existed at load time" with
    # "a page existed with the empty-string version".
    version_js = json_for_script(version)
    # The lone `\n` right after `<textarea ...>`, before `{escape(content)}`,
    # is deliberate -- found auditing this in round 44. Per the HTML spec's
    # own textarea-parsing rule, a LINE FEED that is the very first
    # character of an element's content is silently discarded by the
    # browser; it is NOT part of `.value`. Without this extra newline, a
    # page whose OWN content starts with a blank line (`content` beginning
    # with `\n`) had that leading `\n` eaten the same way -- confirmed live
    # (Playwright): loading a page saved as `"\n\nSecond line\n"` back into
    # this editor read `.value` as `"\nSecond line\n"`, one blank line
    # already gone before the user typed anything. Hitting Save at that
    # point -- the common case for someone who opened the editor just to
    # fix something further down -- silently wrote the corrupted, one-line-
    # shorter content back over the real page. The standard fix is this
    # extra leading `\n`: the browser's stripping rule consumes THIS
    # newline instead (it's now the first character), so whatever
    # `content` itself starts with -- including its own leading blank
    # line(s) -- survives into `.value` untouched.
    body = f"""
{_doc_header(path)}
<h1>Edit</h1>
<label class="sr-only" for="wiki-editor">Page content</label>
<textarea id="wiki-editor" class="wiki-editor">
{escape(content)}</textarea>
<div class="wiki-toolbar">
  <label class="sr-only" for="wiki-message">Edit summary</label>
  <input id="wiki-message" type="text" placeholder="Edit summary (optional)">
  <button onclick="saveWikiPage()">Save</button>
  <a href="/wiki/{quote(path)}">Cancel</a>
</div>
<script>
const WIKI_PAGE_PATH = {path_js};
// The version this editor loaded the page AT -- `null` if the page didn't
// exist yet (see edit_page_view()'s own comment). Sent back as If-Match
// (an existing page) / If-None-Match (a not-yet-created one) below, the
// SAME RFC 7232 optimistic-concurrency protection PUT /pages/{{path}}
// already offers every other caller -- found auditing this in round 31:
// this browser editor was the one place in the whole app that never used
// it at all, so two people editing the same page through the normal UI
// around the same time got a silent last-write-wins outcome, with no
// warning to either of them that the other's edit had just been discarded.
const WIKI_PAGE_VERSION = {version_js};
async function saveWikiPage() {{
  const content = document.getElementById('wiki-editor').value;
  const message = document.getElementById('wiki-message').value;
  const headers = {{'Content-Type': 'application/json'}};
  if (WIKI_PAGE_VERSION === null) {{
    headers['If-None-Match'] = '*';  // create-only: refuse if someone else created this page first
  }} else {{
    headers['If-Match'] = JSON.stringify(WIKI_PAGE_VERSION);  // RFC 7232 entity-tag = quoted-string
  }}
  // Wrapped in try/catch -- found auditing this in round 36. `fetch()`
  // itself REJECTS (doesn't resolve to a Response at all) on a
  // network-level failure -- a dropped connection, an ad blocker/
  // extension, a corporate proxy, a transient DNS blip -- distinct from
  // every HTTP-status-based outcome the branches below already handle.
  // Before this fix, that rejection propagated out of this function as
  // an uncaught `TypeError` (verified live: "Failed to fetch" in the
  // console), with no `alert()`, no `dialog` event, nothing -- the page
  // just sat on the edit screen with zero indication anything went
  // wrong. Ironic given this function's OWN 412-branch comment already
  // explains why leaving a save failure unclear is exactly the wrong
  // outcome to risk: the user's edits aren't lost (still in the
  // textarea), but they have no way to tell the save didn't happen and
  // may navigate away believing it succeeded.
  try {{
    const resp = await fetch('/pages/' + WIKI_PAGE_PATH.split('/').map(encodeURIComponent).join('/'), {{
      method: 'PUT',
      headers: headers,
      body: JSON.stringify({{content, message}}),
    }});
    if (resp.ok) {{
      window.location.href = '/wiki/' + WIKI_PAGE_PATH.split('/').map(encodeURIComponent).join('/');
    }} else if (resp.status === 412) {{
      // A precondition failure specifically means someone else's edit (or
      // create) landed since this editor was opened -- a plain "Save
      // failed" would leave the user thinking it was a transient/server
      // error and encourage exactly the wrong fix (just retry, silently
      // clobbering the other edit anyway). Named explicitly so the user
      // knows to reload and reconcile instead.
      alert(
        'This page was changed by someone else since you started editing. ' +
        'Reload the page to see the latest version, then re-apply your changes.',
      );
    }} else {{
      const errBody = await resp.json().catch(() => ({{}}));
      alert('Save failed: ' + (errBody.detail || resp.status));
    }}
  }} catch (e) {{
    alert('Save failed: ' + e.message + ' -- your edits are still in the editor, check your connection and try again.');
  }}
}}
</script>
"""
    return HTMLResponse(page_shell(f"Editing {path}", body, sidebar=_sidebar_html(storage, path)))


@router.get("/wiki/{path:path}/history")
def history_view(
    path: str,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    a: str | None = None,
    b: str | None = None,
) -> HTMLResponse:
    try:
        entries = storage.get_history(path)
    except PageNotFoundError as exc:
        # Rendered as a page_shell-wrapped HTML page, not left to the
        # app-wide JSON exception handlers in wiki_api/errors.py: those are
        # correct for the JSON API, but would otherwise dump raw
        # application/json into this HTML view, breaking out of the wiki
        # UI shell (no nav, no styling) — the same reasoning view_page
        # already applies for its own PageNotFoundError case.
        return HTMLResponse(error_page(404, str(exc), sidebar=_sidebar_html(storage, path)), status_code=404)
    except InvalidPagePathError as exc:
        # Same reasoning, different exception -- a malformed path (bad
        # characters, missing .md, a stale/hand-edited URL) shouldn't leak
        # JSON into this HTML view either. 400, matching what the app-wide
        # handler would have used anyway.
        return HTMLResponse(error_page(400, str(exc), sidebar=_sidebar_html(storage)), status_code=400)
    except StorageCorruptionError as exc:
        # Same reasoning again -- a corrupted .srcs history file (see
        # storage/local.py's get_history) shouldn't leak raw JSON into this
        # HTML view either. Found auditing this in round 8: this route (and
        # version_view/the diff sub-section below) were the ones missed
        # when StorageCorruptionError handling was added to every storage
        # method in round 7 -- storage.py itself was covered everywhere,
        # but not every HTML view calling into it. 500, matching what the
        # app-wide handler would have used anyway.
        return HTMLResponse(error_page(500, str(exc), sidebar=_sidebar_html(storage, path)), status_code=500)
    except StorageMisconfiguredError as exc:
        # Same reasoning again -- found auditing this in round 10, missed
        # across all 8 routes in this file. No `sidebar=` -- unlike
        # StorageCorruptionError just above (that one only means THIS
        # page's history is corrupted; storage itself, and therefore
        # _sidebar_html(storage, ...), is still fine), a misconfigured
        # root means _sidebar_html would just raise the same exception
        # again -- see list_pages_view's identical fix for the full
        # reasoning.
        return HTMLResponse(error_page(500, str(exc)), status_code=500)
    except StorageAccessError as exc:
        # Same reasoning as edit_page_view's identical fix -- found
        # auditing this in round 12: never imported into this file at all,
        # so it fell through to the app-wide raw-JSON 500 handler. Like
        # StorageCorruptionError just above (not StorageMisconfiguredError),
        # this is scoped to THIS page's history, so `sidebar=` is safe.
        return HTMLResponse(error_page(500, str(exc), sidebar=_sidebar_html(storage, path)), status_code=500)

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
    except (
        PageNotFoundError,
        VersionNotFoundError,
        InvalidPagePathError,
        PageEncodingError,
        StorageCorruptionError,
        StorageAccessError,
        StorageMisconfiguredError,
    ):
        pass

    # "Delta spine": entries render newest-first (get_history's contract),
    # so index 0 is always HEAD. Fading opacity with distance from HEAD
    # (capped at 0.5, applied only to the row's decorative dot marker --
    # see templates.py's `.delta-node::before` comment for why it's not on
    # the row's real text) visualizes the actual reverse-delta storage
    # model underneath -- HEAD is the one full copy, everything behind it
    # is progressively "further from the whole picture".
    rows = []
    for i, e in enumerate(entries):
        fade = min(i * 0.09, 0.5)
        head_tag = '<span class="head-tag">HEAD</span>' if i == 0 else ""
        rows.append(
            f'<li class="delta-node" style="--fade:{fade:.2f}">'
            f"{head_tag}{version_badge(e.version)} "
            f"{_meta_text(e.author, e.date, e.message)} "
            f'<a href="/wiki/{quote(path)}/versions/{quote(e.version)}">view</a>'
            f"</li>"
        )
    rows_html = "".join(rows)

    diff_html = ""
    if a and b:
        try:
            # `.diff` -- `diff_versions()` returns a `Diff` (path + diff
            # text), not a bare `str`, as of round 42 (see that dataclass's
            # own docstring, storage/base.py) -- this view already has its
            # own canonical `path` from `get_history()` above, so only the
            # diff text half is needed here.
            diff_text = storage.diff_versions(path, a, b).diff
            diff_body = _render_diff_lines(diff_text) if diff_text else "(no textual difference)"
            diff_html = f'<h2>Diff {escape(a)} → {escape(b)}</h2><pre class="diff-view">{diff_body}</pre>'
        except (
            PageNotFoundError,
            VersionNotFoundError,
            StorageCorruptionError,
            StorageAccessError,
            StorageMisconfiguredError,
        ) as exc:
            # A sub-section of an otherwise-successful history page, so a
            # full error_page here would be wrong — show it in place.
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
            # gap version_view() (a few lines below) already closed for
            # its own, near-identical get_version() call; this diff
            # sub-section was the one place it was missed.
            diff_html = f'<p class="meta">{escape(str(exc))}</p>'

    body = f"""
{_doc_header(path)}
<h1>History</h1>
<p>{_page_link(path)}</p>
<ol class="delta-spine">{rows_html or '<li class="empty-state">No history yet.</li>'}</ol>
<form method="get" action="/wiki/{quote(path)}/history" class="diff-form">
  <label>Diff <input name="a" value="{escape(a or "")}" placeholder="from"></label>
  <label>&rarr; To <input name="b" value="{escape(b or "")}" placeholder="to"></label>
  <button type="submit">Compare</button>
</form>
{diff_html}
"""
    return HTMLResponse(page_shell(f"History: {path}", body, sidebar=_sidebar_html(storage, path)))


@router.get("/wiki/{path:path}/versions/{version:version}")
def version_view(path: str, version: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    try:
        page = storage.get_version(path, version)
    except (PageNotFoundError, VersionNotFoundError) as exc:
        return HTMLResponse(error_page(404, str(exc), sidebar=_sidebar_html(storage, path)), status_code=404)
    except InvalidPagePathError as exc:
        return HTMLResponse(error_page(400, str(exc), sidebar=_sidebar_html(storage)), status_code=400)
    except StorageCorruptionError as exc:
        # Same "HTML shell, not raw JSON" reasoning as InvalidPagePathError
        # above -- get_version() can raise this too (a corrupted .srcs
        # file), and this route was one of the two missed when
        # StorageCorruptionError handling was added everywhere in round 7
        # (see history_view's identical fix, added in round 8).
        return HTMLResponse(error_page(500, str(exc), sidebar=_sidebar_html(storage, path)), status_code=500)
    except StorageMisconfiguredError as exc:
        # Same reasoning again -- found auditing this in round 10, missed
        # across all 8 routes in this file. No `sidebar=` -- see
        # list_pages_view's identical fix for why.
        return HTMLResponse(error_page(500, str(exc)), status_code=500)
    except StorageAccessError as exc:
        # Same reasoning as edit_page_view's identical fix -- found
        # auditing this in round 12: never imported into this file at all.
        return HTMLResponse(error_page(500, str(exc), sidebar=_sidebar_html(storage, path)), status_code=500)
    # Canonical path, not the raw URL parameter, from here on -- same fix
    # and reasoning as view_page()'s own identical one (round 22, missed
    # for this route until round 23). `page.path` (PageContent's own
    # field) is already the RESOLVED path get_version() returns.
    path = page.path
    # Explicit <h1>, not just _doc_header()'s own <div>/<span> -- found
    # auditing this in round 24: unlike view_page() (whose body is the
    # page's own MARKDOWN-rendered content, which normally supplies its
    # own <h1> from a "# Title" line -- see _toc_html's own docstring on
    # that assumption), this route's `page.content` is shown verbatim in a
    # `<pre>`, NEVER markdown-rendered, so even a page starting with
    # "# Title" stays literal, escaped text here -- there was no path to a
    # document heading at all, on every single historical-version page,
    # regardless of content. A screen-reader user navigating by heading
    # (the standard SR page-orientation technique) found nothing
    # identifying the page here, unlike every other route in this file.
    # The lone `\n` right after `<pre>`, before `{escape(page.content)}`, is
    # deliberate -- found auditing this in round 44, same root cause and
    # fix as edit_page_view()'s own identical one (see that route's
    # comment). Per the HTML spec, a LINE FEED that is the very first
    # character of a `<pre>` element's content is silently discarded by
    # the browser's parser, exactly as it is for `<textarea>` -- confirmed
    # live via Playwright: a version whose content was `"\n\nSecond
    # line\n"` (starting with a real blank line) rendered with
    # `document.querySelector('pre').textContent` reading back as
    # `"\nSecond line\n"`, one blank line silently gone from the DISPLAYED
    # historical content -- lower severity than the editor's own version
    # of this bug (nothing gets written back, this route is read-only),
    # but still a wrong, silently-lossy rendering of what that version's
    # content actually was. The extra leading `\n` is consumed by the
    # browser's own stripping rule instead, so `page.content` -- including
    # any leading blank line(s) of its own -- renders untouched.
    body = f"""
<h1>{escape(path)} @ v{escape(version)}</h1>
{_doc_header(path, badge=version_badge(version))}
<p class="meta">{_page_link(path)} · <a href="/wiki/{quote(path)}/history">history</a></p>
<pre>
{escape(page.content)}</pre>
"""
    return HTMLResponse(page_shell(f"{path} @ v{version}", body, sidebar=_sidebar_html(storage, path)))


# -- bare page view -------------------------------------------------------------


@router.get("/wiki/{path:path}")
def view_page(path: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    try:
        page = storage.read_page(path)
    except PageNotFoundError:
        body = f"""
{_doc_header(path)}
<h1>{escape(path)}</h1>
<p>This page doesn't exist yet.</p>
<p><a class="button" href="/wiki/{quote(path)}/edit">Create this page</a></p>
"""
        return HTMLResponse(page_shell(path, body, sidebar=_sidebar_html(storage, path)), status_code=404)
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
        return HTMLResponse(error_page(400, str(exc), sidebar=_sidebar_html(storage)), status_code=400)
    except PageEncodingError as exc:
        return HTMLResponse(error_page(422, str(exc), sidebar=_sidebar_html(storage, path)), status_code=422)
    except StorageMisconfiguredError as exc:
        # Same reasoning again -- found auditing this in round 10, missed
        # across all 8 routes in this file. No `sidebar=` -- see
        # list_pages_view's identical fix for why.
        return HTMLResponse(error_page(500, str(exc)), status_code=500)
    except StorageAccessError as exc:
        # Same reasoning as edit_page_view's identical fix -- found
        # auditing this in round 12: never imported into this file at all.
        return HTMLResponse(error_page(500, str(exc), sidebar=_sidebar_html(storage, path)), status_code=500)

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
    # in `_render_sidebar_tree()` could never match either, for the
    # identical reason -- the sidebar tree is built from the same
    # list_page_paths() call. A working page view whose own "Local graph"
    # feature and nav highlight silently do nothing, with zero indication
    # anything went wrong.
    path = page.path

    # list_page_paths()/get_backlinks() below are a SECOND pair of storage
    # calls, made after read_page() (above) already succeeded -- and
    # StorageMisconfiguredError isn't only raised from the very first
    # storage call a request makes; WIKI_ROOT can become unusable at any
    # point (a network/FUSE-mounted root unmounting mid-request, a
    # permission change race). Left unguarded, either of these used to
    # propagate straight past this route's own try/except above (which
    # only wraps read_page()) to the app-wide raw-JSON 500 handler,
    # instead of the styled error_page() HTML shell every other
    # StorageMisconfiguredError case in this file already gets (found
    # auditing this in round 13). No `sidebar=` -- see list_pages_view's
    # identical fix above for why (building it would hit the same failure).
    try:
        _meta, body_md = markup.split_frontmatter(page.content)
        known_paths = storage.list_page_paths()
        content_html = render.render_page_html(body_md, known_paths)
        backlinks = storage.get_backlinks(path)
    except (StorageMisconfiguredError, StorageAccessError) as exc:
        # StorageAccessError added in round 19: list_page_paths() (called
        # both directly above and transitively via get_backlinks()) can
        # raise it (round 18) on a single OTHER page's permission blip
        # mid-scan, not just from a misconfigured root -- this block's
        # own StorageMisconfiguredError catch (added round 13) was never
        # extended to it.
        return HTMLResponse(error_page(500, str(exc)), status_code=500)
    backlinks_html = "".join(f"<li>{_page_link(p)}</li>" for p in backlinks)
    backlinks_html = backlinks_html or '<li class="empty-state">No backlinks.</li>'

    # Fallback <h1>, added ONLY when the page's own rendered content
    # doesn't already supply a genuine TOP-LEVEL one -- found auditing
    # this in round 24. _toc_html()'s own docstring already assumes "h1
    # (the page's own title, already shown as the article heading) is
    # skipped" -- but nothing actually GUARANTEED that assumption: an
    # ordinary, unremarkable page whose markdown body is just paragraphs/
    # lists (no leading "# Title") left the entire rendered document,
    # chrome included, with zero heading elements at all -- a
    # screen-reader user navigating by heading (the standard SR
    # page-orientation technique) found nothing identifying the page.
    # `_content_has_a_top_level_h1()` (round 38, replacing a naive
    # `"<h1" in content_html` substring check -- see that function's own
    # docstring for the concrete failure it fixes: a heading nested inside
    # a blockquote/callout also matches "<h1" but isn't the page's own
    # title) is what actually decides this now. Using `path` (the page's
    # own name) as the fallback heading text, escaped the same way every
    # other <h1> built from a path in this file already is
    # (list_pages_view/tag_view/etc.).
    fallback_h1 = "" if _content_has_a_top_level_h1(content_html) else f"<h1>{escape(path)}</h1>"
    # id="page-content" -- templates.KATEX_HEAD's renderMathInElement()
    # call is scoped to THIS element specifically (round 28), not the
    # unscoped document.body it originally shipped with -- see that
    # constant's own docstring for why an unscoped scan is a real,
    # anonymously-reachable content-integrity bug for this app (no auth,
    # near-unrestricted page-path characters). This is the ONE element
    # that can ever contain a real class="math" span this server itself
    # rendered, so it's the only element KaTeX should ever be pointed at.
    body = f"""
{_doc_header(path, badge=version_badge(page.version, head=True))}
{fallback_h1}
<article id="page-content">{content_html}</article>
"""
    # The right-hand rail: this wiki's own addition (meta/edit-links/
    # Backlinks) stacked below the AxFlow/Nextra-shaped "on this page" TOC
    # -- a real grid column now (templates.page_shell's `toc` param), not
    # nested inside `body` the way it used to be (see _CSS's
    # .shell-layout comment for why that nesting was the actual layout bug).
    toc = f"""
{_toc_html(content_html)}
<p>{_meta_text(page.author, page.date)}<br>
  <a href="/wiki/{quote(path)}/edit">Edit</a>
  · <a href="/wiki/{quote(path)}/history">History</a>
  · <a href="/graph-page?focus={quote(path)}">Local graph</a>
</p>
<h2>Backlinks</h2>
<ul class="backlinks">{backlinks_html}</ul>
"""
    # Only pages that actually contain math pay for loading KaTeX (a CDN
    # round-trip from the viewer's browser, not this server -- see
    # templates.KATEX_HEAD's docstring for why that's an accepted, scoped
    # exception rather than a silent violation of the "no external
    # services" principle). Detected by the CSS class mistune's own math
    # plugin renders math spans/divs with, not by re-scanning raw markdown.
    extra_head = KATEX_HEAD if 'class="math"' in content_html else ""
    return HTMLResponse(page_shell(path, body, extra_head=extra_head, sidebar=_sidebar_html(storage, path), toc=toc))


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
        return HTMLResponse(error_page(400, "tag must not be empty", sidebar=_sidebar_html(storage)), status_code=400)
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
        # own graph-view tag-node click handler (`_GRAPH_SCRIPT`, further
        # down this file, which builds a tag href by joining `/`-split
        # segments back together) is exactly the kind of place an
        # off-by-one could produce this same shape.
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
        return HTMLResponse(
            error_page(
                400,
                "tag must not contain an empty ('//' or leading/trailing '/') segment",
                sidebar=_sidebar_html(storage),
            ),
            status_code=400,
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
        return HTMLResponse(error_page(500, str(exc)), status_code=500)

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
            # error_page() every other StorageMisconfiguredError case in
            # this file gets, instead of silently returning a partial,
            # misleadingly-incomplete tag index (found auditing this in
            # round 14; this was the one remaining call site in this file
            # that never caught this exception at all).
            return HTMLResponse(error_page(500, str(exc)), status_code=500)
        except (PageNotFoundError, InvalidPagePathError, PageEncodingError, StorageAccessError):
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
            continue
        if tag in markup.extract_tags(content):
            matches.append(p)
    empty = '<li class="empty-state">No pages tagged.</li>'
    items = "".join(f"<li>{_page_link(p)}</li>" for p in sorted(matches)) or empty
    body = f'<h1>#{escape(tag)}</h1><ul class="page-list">{items}</ul>'
    return HTMLResponse(page_shell(f"#{tag}", body, sidebar=_sidebar_html(storage)))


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
        return HTMLResponse(error_page(500, str(exc)), status_code=500)
    items = "".join(
        f"<li>{version_badge(c.version)} {_page_link(c.path)} {_meta_text(c.author, c.date, c.message)}</li>"
        for c in changes
    )
    empty = '<li class="empty-state">Nothing yet.</li>'
    body = f'<h1>Recent changes</h1><ul class="page-list">{items or empty}</ul>'
    return HTMLResponse(page_shell("Recent changes", body, sidebar=_sidebar_html(storage)))


# -- link graph -----------------------------------------------------------------

# Plain (non-f) string on purpose: this is pure client-side JS with plenty of
# its own literal `{}` (object literals, function bodies) — keeping it out of
# an f-string means none of that needs doubling. The only dynamic piece is
# GRAPH_DATA, injected as a separate <script> tag by graph_view() below via
# templates.json_for_script (same XSS-safe pattern edit_page_view uses for
# WIKI_PAGE_PATH — page paths, tag names, and unresolved link text are all
# attacker-controlled strings that can contain "</script").
#
# Drives a vendored Cytoscape.js instance (wiki_api/static/vendor/, mounted
# at /static by main.py) rather than the hand-rolled SVG force layout this
# used to be -- see this module's docstring for why. What's built on top of
# it, matching what Obsidian's graph view actually offers day to day:
#   - zoom/pan + node drag: Cytoscape's default gesture handling, no code
#   - node size by link-degree (computed once from GRAPH_DATA.edges, not
#     recomputed as tag nodes/edges are toggled in and out)
#   - tag nodes ("Show tags"): built lazily from GRAPH_DATA.page_tags on
#     first toggle, not baked into the initial element set -- most sessions
#     never touch the toggle, so most sessions never pay for them
#   - search-filter: dims (not hides) non-matching nodes/edges, same as
#     Obsidian's graph filter -- context stays visible, just de-emphasized
#   - orphan toggle: hides nodes with zero *link* degree (tag-only
#     connections don't count -- see refreshVisibility)
#   - local graph: an N-hop neighborhood around GRAPH_DATA.focus (set via
#     graph_view()'s `?focus=` query param, e.g. from the page view's
#     "Local graph" link), breadth-first over link edges only
#   - repel/link-distance sliders re-run the `cose` layout live
# Clicking an existing/unresolved page node navigates to it (unresolved
# still routes through the "doesn't exist yet" view a red wikilink anywhere
# else in the app goes to, so creating a page from the graph works the same
# way -- see render.py's _make_wikilink_renderer); clicking a tag node goes
# to that tag's index. Cytoscape's tap gesture already distinguishes a
# click from a drag on its own, unlike the old hand-rolled version.
_GRAPH_SCRIPT = """
(function () {
  const container = document.getElementById("graph-cy");
  if (!container) return;

  const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  // Resolved once at load, not re-read per style computation (Cytoscape
  // warns function-valued style properties carry real per-frame cost) --
  // the trade-off is these colors don't live-update on an OS theme flip
  // without a page reload, same as the rest of this page's inline SVG/JS
  // already implicitly assumed.
  const COLOR = {
    accent: cssVar("--accent"),
    inkDim: cssVar("--ink-dim"),
    del: cssVar("--del"),
    rule: cssVar("--rule"),
    bgRaised: cssVar("--bg-raised"),
  };

  function hrefFor(node) {
    const kind = node.data("kind");
    if (kind === "tag") {
      // Segment-by-segment encodeURIComponent (NOT one encodeURIComponent
      // over the whole tag name, which would turn a literal "/" into
      // "%2F"), mirroring the page-path branch below and render.py's own
      // render_tag() (quote(tag), whose default safe="/" leaves slashes
      // alone) -- found auditing this: a plain encodeURIComponent() here
      // produced a %2F the /tags/{tag:path} route (see views.py's tag_view)
      // doesn't decode back into a path separator, so a hierarchical tag
      // node's link (e.g. "#project/sub") 404'd from the graph, even after
      // the same bug was fixed on the server-rendered side.
      return "/tags/" + node.data("tagName").split("/").map(encodeURIComponent).join("/");
    }
    // Unresolved-link targets are raw, unnormalized wikilink text (see
    // storage/local.py's get_link_graph) -- may or may not already end in
    // ".md" (e.g. a literal `[[Missing.md]]`). Mirrors render.py's
    // _unresolved_page_href() normalization (check first, don't
    // unconditionally append) -- found auditing this: this second,
    // independent href-construction site had reintroduced the exact
    // double-".md" bug that helper was written to fix.
    //
    // toLowerCase().endsWith(".md"), NOT a bare .endsWith(".md") -- the
    // `path` value here already went through markup.normalize_wikilink_target()
    // server-side (storage/local.py's get_link_graph), which checks
    // case-INsensitively (`target.lower().endswith(".md")`) specifically so
    // a target like "Weird.MD" is left unchanged rather than becoming
    // "Weird.MD.md" (see tests/test_markup.py's own
    // test_normalize_wikilink_target_md_suffix_check_is_case_insensitive).
    // This JS re-derivation used to only replicate the "check first" half
    // of that fix, not the case-insensitivity half: for path="Weird.MD",
    // the bare `.endsWith(".md")` is false (case mismatch), so it appended
    // a second suffix -> "/wiki/Weird.MD.md" -- a different, wrong URL from
    // the "/wiki/Weird.MD" both the rendered page's own wikilink and this
    // same graph page's own keyboard-accessible fallback list produce for
    // the identical node (found auditing this in round 17).
    let path = node.data("path");
    if (kind === "unresolved" && !path.toLowerCase().endsWith(".md")) path += ".md";
    const segments = path.split("/").map(encodeURIComponent).join("/");
    return "/wiki/" + segments;
  }

  const linkDegree = new Map();
  GRAPH_DATA.nodes.concat(GRAPH_DATA.unresolved).forEach((id) => linkDegree.set(id, 0));
  GRAPH_DATA.edges.forEach((e) => {
    linkDegree.set(e.source, (linkDegree.get(e.source) || 0) + 1);
    linkDegree.set(e.target, (linkDegree.get(e.target) || 0) + 1);
  });
  const maxDegree = Math.max(1, ...linkDegree.values());

  // Cytoscape.js elements (nodes AND edges) share ONE flat id namespace, but
  // the raw text these ids are built from doesn't: a page path, an
  // unresolved wikilink's literal target text, and a tag name are three
  // independently-attacker/author-controlled strings with no shared
  // charset restriction between them. Before this prefixing, a tag node
  // used a bare "tag:" + name id while page/unresolved nodes used their
  // raw text as-is -- so a page containing `[[tag:demo]]` (a perfectly
  // legal wikilink target) collided with an actual `#demo` tag's node id,
  // and cy.add() silently no-ops on a duplicate id, dropping one node and
  // misrouting clicks on the other. Giving every category its own
  // mandatory prefix ("page:"/"unresolved:"/"tag:") makes collision
  // provably impossible instead of merely unlikely: the three prefixes
  // start with different characters, so a full id string built under one
  // prefix can never equal one built under another, regardless of what the
  // author-controlled remainder contains. The original unprefixed text is
  // kept in a separate `path`/`tagName` data field (see hrefFor above) so
  // nothing needs to parse/strip the prefix back off.
  const nodeIdSet = new Set(GRAPH_DATA.nodes);
  const pageEls = GRAPH_DATA.nodes.map((id) => ({
    data: { id: "page:" + id, label: id.replace(/\\.md$/, ""), kind: "page", linkDegree: linkDegree.get(id), path: id },
  }));
  const unresolvedEls = GRAPH_DATA.unresolved.map((id) => ({
    data: { id: "unresolved:" + id, label: id, kind: "unresolved", linkDegree: linkDegree.get(id), path: id },
  }));
  const linkEdgeEls = GRAPH_DATA.edges.map((e, i) => ({
    data: {
      id: "link-" + i,
      // e.source is always a real page (an edge is only ever recorded
      // starting from a page that contains the wikilink -- see
      // storage.get_link_graph); e.target may resolve to a real page or
      // stay unresolved, hence the lookup.
      source: "page:" + e.source,
      target: (nodeIdSet.has(e.target) ? "page:" : "unresolved:") + e.target,
      kind: "link",
    },
  }));

  let tagEls = null; // built lazily -- see showTagsCheckbox below
  function buildTagEls() {
    const seen = new Set();
    const els = [];
    let tagLinkIndex = 0;
    Object.entries(GRAPH_DATA.page_tags).forEach(([page, tags]) => {
      tags.forEach((tag) => {
        const tagId = "tag:" + tag;
        if (!seen.has(tagId)) {
          seen.add(tagId);
          els.push({ data: { id: tagId, label: "#" + tag, kind: "tag", tagName: tag } });
        }
        // "tag-link-" + an incrementing counter, not "tag-" + page + "-" +
        // tag: bare string concatenation with no delimiter-escaping let
        // two distinct (page, tag) pairs collide on the same id whenever
        // one's page name + tag happened to overlap with another's (e.g.
        // page "a.md" + tag "b.md-c" produces the identical string as page
        // "a.md-b.md" + tag "c") -- the exact node-id collision class this
        // file's own page:/unresolved:/tag: prefixing already fixed
        // elsewhere (see the comment above pageEls), just not applied to
        // this edge id. cy.add() silently drops whichever element loses
        // the collision (found auditing this). An edge's id is never read
        // back by anything here, so a plain unique counter is sufficient
        // and avoids the whole class of collision by construction, the
        // same way linkEdgeEls' "link-" + i ids already do below.
        els.push({
          data: { id: "tag-link-" + tagLinkIndex++, source: "page:" + page, target: tagId, kind: "tag-link" },
        });
      });
    });
    return els;
  }

  const cy = cytoscape({
    container: container,
    elements: pageEls.concat(unresolvedEls, linkEdgeEls),
    style: [
      {
        selector: "node",
        style: {
          "background-color": COLOR.accent,
          label: "data(label)",
          "font-family": '"SF Mono", "JetBrains Mono", ui-monospace, monospace',
          "font-size": 9,
          color: COLOR.inkDim,
          "text-valign": "bottom",
          "text-margin-y": 4,
          width: "mapData(linkDegree, 0, " + maxDegree + ", 14, 46)",
          height: "mapData(linkDegree, 0, " + maxDegree + ", 14, 46)",
        },
      },
      {
        selector: 'node[kind = "unresolved"]',
        style: {
          "background-color": COLOR.bgRaised,
          "border-width": 1.6,
          "border-style": "dashed",
          "border-color": COLOR.del,
          color: COLOR.del,
          width: 12,
          height: 12,
        },
      },
      {
        selector: 'node[kind = "tag"]',
        style: {
          shape: "diamond",
          "background-color": COLOR.inkDim,
          width: 16,
          height: 16,
          "font-size": 8.5,
        },
      },
      {
        selector: "edge",
        style: {
          width: 1,
          "line-color": COLOR.rule,
          "curve-style": "haystack",
          "target-arrow-shape": "none",
        },
      },
      {
        selector: 'edge[kind = "tag-link"]',
        style: { "line-style": "dashed", width: 0.8, opacity: 0.55 },
      },
      { selector: ".graph-dim", style: { opacity: 0.15 } },
    ],
  });

  cy.on("tap", "node", (evt) => {
    window.location.href = hrefFor(evt.target);
  });

  // -- controls --------------------------------------------------------------

  const searchInput = document.getElementById("graph-search");
  const showTagsCheckbox = document.getElementById("graph-show-tags");
  const hideOrphansCheckbox = document.getElementById("graph-hide-orphans");
  const repelSlider = document.getElementById("graph-repel");
  const linkDistSlider = document.getElementById("graph-link-dist");
  const depthControl = document.getElementById("graph-depth-control");
  const depthValueEl = document.getElementById("graph-depth-value");
  const depthDownBtn = document.getElementById("graph-depth-down");
  const depthUpBtn = document.getElementById("graph-depth-up");
  const fitBtn = document.getElementById("graph-fit");

  let depth = GRAPH_DATA.depth;
  let focusSet = null; // null = no local-graph filter, show everything
  // The focus/root node's OWN element id (or null when there's no active
  // local-graph focus at all) -- found auditing this in round 42.
  // Mirrors computeFocusSet()'s own id-reconstruction below exactly
  // (same category-prefix reasoning, see that function's own comment):
  // GRAPH_DATA.focus never changes after the page loads (it's set once,
  // server-side, from graph_view()'s own `?focus=` query param), so this
  // only needs computing once, not recomputed on every refreshVisibility()
  // call the way focusSet itself is (that one legitimately changes when
  // the depth control adjusts how far the BFS radius reaches).
  const focusRootId = GRAPH_DATA.focus
    ? (nodeIdSet.has(GRAPH_DATA.focus) ? "page:" : "unresolved:") + GRAPH_DATA.focus
    : null;

  function computeFocusSet() {
    if (!GRAPH_DATA.focus) return null;
    // GRAPH_DATA.focus is the bare page path or unresolved-target text (see
    // graph_view() below) -- reapply the same category prefix used when
    // the node elements were built above, per the id-collision comment.
    const focusId = (nodeIdSet.has(GRAPH_DATA.focus) ? "page:" : "unresolved:") + GRAPH_DATA.focus;
    const root = cy.getElementById(focusId);
    if (root.empty()) return null;
    const visited = new Set([root.id()]);
    let frontier = [root];
    for (let d = 0; d < depth; d++) {
      const next = [];
      frontier.forEach((n) => {
        n.connectedEdges('[kind = "link"]').forEach((e) => {
          const other = e.source().id() === n.id() ? e.target() : e.source();
          if (!visited.has(other.id())) {
            visited.add(other.id());
            next.push(other);
          }
        });
      });
      frontier = next;
    }
    return visited;
  }

  function refreshVisibility() {
    const q = searchInput.value.trim().toLowerCase();
    cy.batch(() => {
      // Pages/unresolved-links first, tag nodes second (deliberately two
      // passes, not one `cy.nodes().forEach`): a tag node's own visibility
      // depends on whether any page it's attached to survived the
      // focus/orphan filters below, so those filters have to already be
      // applied and reflected in .style("display") before the tag pass
      // reads it (see the tag branch's `hasVisiblePage` check).
      cy.nodes('[kind != "tag"]').forEach((n) => {
        let hidden = false;
        if (focusSet && !focusSet.has(n.id())) hidden = true;
        // `n.id() !== focusRootId` -- found auditing this in round 42:
        // without this exemption, viewing the LOCAL graph around a page
        // that itself has zero link-degree (no incoming/outgoing
        // wikilinks -- only tags, or a truly isolated page) and toggling
        // "Hide orphans" hid the FOCUS node itself, since this check ran
        // unconditionally after the focus-set check above with no
        // awareness that the root/focus node is never meant to be
        // treated as an ordinary orphan -- leaving both the Cytoscape
        // canvas and its keyboard-accessible fallback list
        // (syncFallbackListVisibility() mirrors canvas display 1:1)
        // completely empty, while the "Local graph around X" banner and
        // depth control still rendered as if a graph were present.
        if (!hidden && hideOrphansCheckbox.checked && n.id() !== focusRootId && n.data("linkDegree") === 0) {
          hidden = true;
        }
        n.style("display", hidden ? "none" : "element");
        const dim = !hidden && q.length > 0 && !n.data("label").toLowerCase().includes(q);
        n.toggleClass("graph-dim", dim);
      });
      cy.nodes('[kind = "tag"]').forEach((n) => {
        // A tag is only worth showing if tags are toggled on AND at least
        // one page it's attached to is itself visible -- otherwise (found
        // auditing this) a tag whose every tagged page fell outside the
        // local-graph focus radius, or got hidden by "Hide orphans",
        // rendered as a disconnected floating diamond with no visible
        // edges, since this branch used to only ever check
        // showTagsCheckbox and never consulted focusSet/hideOrphans at all.
        let hidden = !showTagsCheckbox.checked;
        if (!hidden) {
          const hasVisiblePage = n.connectedEdges('[kind = "tag-link"]').some(
            (e) => (e.source().id() === n.id() ? e.target() : e.source()).style("display") !== "none",
          );
          if (!hasVisiblePage) hidden = true;
        }
        n.style("display", hidden ? "none" : "element");
        const dim = !hidden && q.length > 0 && !n.data("label").toLowerCase().includes(q);
        n.toggleClass("graph-dim", dim);
      });
      cy.edges().forEach((e) => {
        let hidden = e.source().style("display") === "none" || e.target().style("display") === "none";
        if (!hidden && e.data("kind") === "tag-link") hidden = !showTagsCheckbox.checked;
        e.style("display", hidden ? "none" : "element");
        e.toggleClass("graph-dim", !hidden && (e.source().hasClass("graph-dim") || e.target().hasClass("graph-dim")));
      });
    });
    syncFallbackListVisibility();
  }

  function syncFallbackListVisibility() {
    // Keeps the keyboard-/screen-reader-accessible `<details
    // class="graph-fallback-list">` list (routers/views.py's own
    // _graph_fallback_list_html()) in sync with whatever the canvas
    // itself currently shows -- found auditing this in round 25. That
    // list used to be rendered ONCE, server-side, reflecting only the
    // depth clamped at page-LOAD time; nothing re-rendered it when the
    // Depth +/- buttons (fully keyboard-operable, and the only
    // information channel this app gives keyboard-only/screen-reader
    // users at all, since the canvas is `role="img"` with no keyboard
    // equivalent) changed the canvas's own local-graph scope -- the list
    // just silently went stale, showing a different neighborhood than
    // what the (invisible-to-them) canvas was now scoped to.
    //
    // Each fallback-list `<li>` carries a `data-node` attribute holding
    // the EXACT SAME id `_GRAPH_SCRIPT`'s own cytoscape elements use
    // (`"page:"`/`"unresolved:"`/`"tag:"`-prefixed, see the node-building
    // code above) -- so this reuses cytoscape's own `.style("display")`
    // (just set by refreshVisibility() above, for every reason it can
    // change: depth, Hide-orphans, Show-tags) as the ONE source of truth
    // for what's currently visible, instead of a second, independent
    // reimplementation of the BFS/filtering logic in JS -- the exact
    // "second reimplementation went stale" failure class this file's own
    // href-building code was already rewritten once to avoid (see
    // unresolved_page_href()'s docstring).
    //
    // The search box is the one exception to "reuse the canvas's own
    // .style('display') as the sole source of truth" above -- found
    // auditing this in round 26. Typing in #graph-search only ever DIMS
    // non-matching canvas nodes/edges (`graph-dim`, an opacity-only CSS
    // class -- see the `dim`/`toggleClass("graph-dim", ...)` lines above),
    // never touches `.style("display")`, by deliberate design: dimming
    // (not hiding) lets a sighted mouse user still see and click a
    // non-matching node if they want to, matching Obsidian's own graph
    // filter behavior (see this file's module docstring). That design is
    // right for the canvas, but it meant search had ZERO effect on this
    // list: a keyboard-only/screen-reader user -- who by definition can't
    // perceive the canvas at all and relies on this list as their ONLY
    // way to browse the graph's contents -- got a fully operable, labeled
    // search input that did visibly nothing for them, while every other
    // control (Depth, Hide orphans, Show tags) correctly narrowed this
    // list down. "Dim" has no accessible-list equivalent (there's no
    // partial/faded state for a screen reader to announce), so a
    // non-matching `<li>` is actually HIDDEN here -- the same "narrow the
    // list down to matches" behavior a search/filter control is normally
    // expected to have, and the closest accessible equivalent to what
    // sighted canvas users already get.
    //
    // Matched against the cytoscape element's own `label` data field
    // (`el.data("label")`), NOT `li.textContent` -- found auditing this
    // in round 32. For a PAGE node, `label` has its ".md" suffix stripped
    // (see the `pageEls` construction above: `label: id.replace(/\\.md$/,
    // "")`), but this `<li>`'s own link text (`_page_link()`,
    // routers/views.py) is the FULL path INCLUDING ".md" -- so the two
    // sides used to compare a query against different underlying text
    // for the very same node. Concrete repro this fix closes: with only
    // `hello.md` present, typing "hello.md" (the name shown everywhere
    // else in this app -- sidebar, page list, backlinks) into the search
    // box DIMMED it on the canvas (`"hello".includes("hello.md")` is
    // false) while the fallback list wrongly kept it visible
    // (`"hello.md".includes("hello.md")` is true) -- the two halves of
    // the same feature disagreeing about which pages match an identical
    // query, for the identical node, on the identical page load. Reusing
    // `el.data("label")` -- the exact value the canvas's own
    // `refreshVisibility()` above already compares `q` against -- keeps
    // both sides provably in sync by construction, the same "reuse the
    // canvas's own state as the one source of truth" principle this
    // function's own docstring already establishes for `hiddenByCanvas`.
    const query = searchInput.value.trim().toLowerCase();
    document.querySelectorAll(".graph-fallback-list li[data-node]").forEach((li) => {
      const el = cy.getElementById(li.dataset.node);
      const hiddenByCanvas = el.empty() || el.style("display") === "none";
      const label = el.empty() ? "" : String(el.data("label"));
      const hiddenBySearch = query.length > 0 && !label.toLowerCase().includes(query);
      li.hidden = hiddenByCanvas || hiddenBySearch;
    });

    // Hides a whole "Pages"/"Not created yet"/"Tags" section (its <h3>
    // AND its now-empty <ul>) once every <li> inside it is hidden --
    // found auditing this in round 33. `_graph_fallback_list_html()`
    // (routers/views.py) only decides once, at server-render time,
    // whether each section's <h3> appears at all -- based on whether
    // that category is non-empty for the WHOLE graph -- but the loop
    // just above only ever toggles individual <li>s. Without this, a
    // search query matching nothing left a "Pages" heading (or "Tags",
    // or "Not created yet") visible with an empty <ul> underneath it --
    // unlike every other list surface in this app (page list, tag view,
    // backlinks all show an explicit empty-state <li> instead), a
    // screen-reader user navigating by heading here landed on a heading
    // followed by silence, with no way to tell whether that's by design
    // or the search simply matched nothing.
    document.querySelectorAll(".graph-fallback-section").forEach((section) => {
      section.hidden = section.querySelectorAll("li[data-node]:not([hidden])").length === 0;
    });
  }

  function runLayout(fit = true) {
    // `fit` defaults to true (re-center/re-scale the viewport to the newly
    // laid-out elements) for the low-frequency, deliberate actions below
    // (initial load, depth +/-, hideOrphans/showTags toggle) where jumping
    // to a fresh view of the new node set is expected. The repel/link-
    // distance sliders pass `false` explicitly: their `input` event fires
    // continuously on every tick of a drag (not just on release), so
    // wiring them to the same fit:true default used to yank the viewport
    // back to an auto-fit on every pixel of the drag, discarding whatever
    // pan/zoom the user had set -- fighting the dedicated Fit button below,
    // which exists precisely so re-fitting is something the user asks for,
    // not something that happens as a side effect of nudging a slider
    // (found auditing this).
    const visible = cy.elements(":visible");
    if (visible.length === 0) return;
    visible
      .layout({
        name: "cose",
        animate: false,
        fit: fit,
        padding: 24,
        nodeRepulsion: Number(repelSlider.value),
        idealEdgeLength: Number(linkDistSlider.value),
        nodeOverlap: 12,
        gravity: 60,
        numIter: 1000,
      })
      .run();
  }

  searchInput.addEventListener("input", refreshVisibility);
  hideOrphansCheckbox.addEventListener("change", () => {
    refreshVisibility();
    runLayout();
  });
  showTagsCheckbox.addEventListener("change", () => {
    if (showTagsCheckbox.checked && tagEls === null) {
      tagEls = buildTagEls();
      cy.add(tagEls);
    }
    refreshVisibility();
    runLayout();
  });
  repelSlider.addEventListener("input", () => runLayout(false));
  linkDistSlider.addEventListener("input", () => runLayout(false));
  fitBtn.addEventListener("click", () => cy.fit(cy.elements(":visible"), 30));

  function setDepth(next) {
    depth = Math.max(1, Math.min(next, 6));
    depthValueEl.textContent = String(depth);
    focusSet = computeFocusSet();
    refreshVisibility();
    runLayout();
  }
  depthDownBtn.addEventListener("click", () => setDepth(depth - 1));
  depthUpBtn.addEventListener("click", () => setDepth(depth + 1));

  if (GRAPH_DATA.focus) {
    focusSet = computeFocusSet();
    if (focusSet) {
      depthControl.style.display = "inline-flex";
      depthValueEl.textContent = String(depth);
    }
  }
  refreshVisibility();
  runLayout();
})();
"""


def _local_graph_node_set(graph: LinkGraph, focus: str, depth: int) -> set[str]:
    """Server-side equivalent of `_GRAPH_SCRIPT`'s `computeFocusSet()` --
    an undirected N-hop BFS over `graph.edges` starting from `focus`.

    Needed so `_graph_fallback_list_html` can be scoped to the SAME local
    neighborhood the canvas is when `?focus=` is set, instead of always
    showing the entire wiki regardless (found auditing this in round 10):
    the canvas's own N-hop filtering happens entirely client-side, computed
    from `GRAPH_DATA` in the browser, so without a server-side equivalent
    the "keyboard-accessible equivalent" list had no way to know about it
    -- defeating the point of both the local-graph declutter feature and
    the accessible fallback for any keyboard/screen-reader user landing on
    a `?focus=` URL. Deliberately re-derives the BFS in Python rather than
    trying to share code with the JS version (no realistic way to do that
    across a server/client boundary here); kept in sync by hand -- same
    "not `\\(...\\)` neighbor as `n.connectedEdges('[kind = \"link\"]')`
    checks both directions" logic as computeFocusSet.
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


def _graph_fallback_list_html(graph: LinkGraph, local_node_set: set[str] | None = None) -> str:
    """A plain, real-`<a>`-tag list of every page/unresolved-link/tag the
    graph shows -- keyboard- and screen-reader-reachable alternative
    navigation, since the Cytoscape canvas itself only responds to a
    mouse/touch tap gesture (_GRAPH_SCRIPT's `cy.on("tap", "node", ...)`)
    with no keyboard equivalent and no tabindex on any node (found
    auditing this: a keyboard-only or screen-reader user could not reach a
    single page/tag from this view at all). Collapsed by default via
    `<details>` -- the same zero-JS disclosure widget `_render_sidebar_tree`
    already uses for folders -- so it doesn't visually compete with the
    canvas for sighted mouse users who don't need it, but (unlike
    `display: none`, which would also hide it from assistive tech) stays
    fully keyboard-reachable either way.

    Reuses `_page_link()` for resolved pages and `render.unresolved_page_href()`
    for unresolved targets -- the same href-normalization helper the
    wikilink/embed renderers use -- rather than a third independent
    reimplementation of "how do I turn this into a /wiki/... URL" (see that
    function's own docstring on why a second copy of this logic, in the
    graph's client-side JS, already went stale once).

    `local_node_set`: when given (a local/`?focus=` graph -- see
    `_local_graph_node_set`), only pages/unresolved-targets/tags actually
    within that N-hop neighborhood are listed, matching what the canvas
    itself shows for the same request. `None` (the default, a full-wiki
    graph) lists everything, same as before this parameter existed.

    Always lists the FULL graph's pages/unresolved-targets/tags (ignoring
    `local_node_set` for which `<li>`s exist, only using it for which
    start out `hidden`) as of round 25 -- see each `<li>`'s own
    `data-node` attribute, matching `_GRAPH_SCRIPT`'s own
    `"page:"`/`"unresolved:"`/`"tag:"`-prefixed cytoscape element id
    scheme exactly. Found auditing this: this list used to be rendered
    ONCE, server-side, reflecting only the depth clamped at page-load
    time -- but the client-side Depth +/- buttons change the canvas's
    local-graph scope entirely in JS, with nothing anywhere re-rendering
    this list to match. For the one class of user this list exists to
    serve (keyboard-only/screen-reader users -- the canvas itself is
    `role="img"` with no keyboard equivalent), the Depth control was a
    broken affordance: it visibly changed an aria-live-announced depth
    number and the (invisible-to-them) canvas, but had zero effect on the
    only content channel they could actually use. `_GRAPH_SCRIPT`'s own
    `syncFallbackListVisibility()` now toggles each `<li>`'s `hidden`
    attribute to match its SAME id's cytoscape element's current
    `display` style, called every time `refreshVisibility()` runs (depth
    change, Hide-orphans toggle, Show-tags toggle) -- reusing the ONE
    place canvas visibility is already decided, rather than a second,
    independent reimplementation of the BFS/filtering logic in JS (this
    function's own docstring already flags that exact class of past bug
    for hrefs specifically; the identical risk applies to filtering logic
    just as much).
    """

    # Renders EVERY page/unresolved-target/tag in the WHOLE graph (not
    # scoped to `local_node_set`), with `hidden` set on the ones outside
    # it -- not filtered out of the DOM entirely -- so `syncFallbackListVisibility()`
    # (_GRAPH_SCRIPT) has an `<li>` to unhide when the user later widens
    # the depth via the +/- buttons; a scoped-out `<li>` would have
    # nothing for it to find.
    def in_local_scope(path: str) -> bool:
        return local_node_set is None or path in local_node_set

    page_items = "".join(
        f'<li data-node="page:{escape(p)}"{"" if in_local_scope(p) else " hidden"}>{_page_link(p)}</li>'
        for p in graph.nodes
    )
    unresolved_items = "".join(
        f'<li data-node="unresolved:{escape(u)}"{"" if in_local_scope(u) else " hidden"}>'
        f'<a class="wikilink wikilink-new" href="{escape(render.unresolved_page_href(u))}">{escape(u)}</a></li>'
        for u in graph.unresolved
    )
    all_tags = sorted({tag for tags in graph.page_tags.values() for tag in tags})
    # A tag is initially shown if at least one of ITS pages is in scope --
    # matches the ORIGINAL (pre-round-25) depth-only scoping this function
    # already applied to tags, preserved here as the correct static/no-JS
    # initial state; `syncFallbackListVisibility()` independently re-syncs
    # it against the canvas's own (additionally showTags-toggle-aware)
    # tag-visibility rule once JS runs, same as every other `<li>` here.
    tag_items = "".join(
        f'<li data-node="tag:{escape(tag)}"'
        f"{'' if any(tag in tags and in_local_scope(p) for p, tags in graph.page_tags.items()) else ' hidden'}>"
        f'<a class="wikitag" href="/tags/{quote(tag)}">#{escape(tag)}</a></li>'
        for tag in all_tags
    )

    # Each section wrapped in `<section class="graph-fallback-section">`
    # -- found auditing this in round 33: these `<h3>` headings are only
    # ever decided ONCE, here, at server-render time, based on whether
    # each category is non-empty for the WHOLE graph -- but
    # syncFallbackListVisibility() (`_GRAPH_SCRIPT` below) only ever
    # toggles `hidden` on individual `<li>` elements in response to the
    # search box (and depth/orphan/show-tags toggles), with no way to
    # notice a whole section's `<ul>` just became empty as a result. A
    # screen-reader user typing a search query that matches nothing
    # landed on a "Pages" heading followed by silence -- unlike every
    # other list surface in this app (page list, tag view, backlinks all
    # render an explicit empty-state `<li>` instead). This wrapper gives
    # `syncFallbackListVisibility()` something to hide as a whole once
    # every `<li>` inside it is hidden -- see that function's own updated
    # comment for the client-side half of this fix.
    sections = []
    if page_items:
        sections.append(f'<section class="graph-fallback-section"><h3>Pages</h3><ul>{page_items}</ul></section>')
    if unresolved_items:
        sections.append(
            f'<section class="graph-fallback-section"><h3>Not created yet</h3><ul>{unresolved_items}</ul></section>',
        )
    if tag_items:
        sections.append(f'<section class="graph-fallback-section"><h3>Tags</h3><ul>{tag_items}</ul></section>')
    if not sections:
        return ""
    return (
        '<details class="graph-fallback-list">'
        "<summary>List view (keyboard-accessible alternative to the graph canvas)</summary>"
        f"{''.join(sections)}"
        "</details>"
    )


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
    # every failure degrades to a styled error_page() instead of leaking
    # raw JSON) -- `?depth=abc` used to 422 with wiki_api/errors.py's
    # app-wide RequestValidationError handler's bare `{"detail": ...}`
    # JSON body, no page_shell/nav/styling at all, unlike every other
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
        return HTMLResponse(error_page(500, str(exc)), status_code=500)
    # NFC-normalized before the membership test -- `graph.nodes`/
    # `graph.unresolved` are always the canonical, as-stored composition
    # (from list_page_paths()/get_link_graph()'s own NFC-normalization of
    # unresolved targets), but `focus` is a raw client-supplied query
    # value that could be a different (but visually identical) Unicode
    # composition -- e.g. NFD-decomposed vs. the NFC-composed name
    # actually stored/returned on a normalization-folding filesystem (this
    # project's own macOS/APFS dev target, and network/cloud-sync mounts).
    # Every OTHER comparison of this exact shape elsewhere in this
    # codebase already NFC-normalizes first (tag_view()'s incoming `tag`
    # param a few dozen lines above, get_backlinks()/get_link_graph()'s
    # own internal matching) -- this was the one remaining raw,
    # un-normalized comparison of that class (found auditing this in
    # round 21). Without it, a mismatched composition silently discarded
    # the local-graph scoping and fell back to the full wiki graph, with
    # `focus=` still visibly present in the URL and no error shown --
    # directly reachable through this app's own UI, since view_page()'s
    # "Local graph" link (`/graph-page?focus={quote(path)}`) reuses the
    # raw, un-normalized `path` straight from the CURRENT request's URL.
    if focus is not None:
        focus = unicodedata.normalize("NFC", focus)
    focus = focus if focus and (focus in graph.nodes or focus in graph.unresolved) else None
    try:
        parsed_depth = int(depth) if depth is not None else 2
    except ValueError:
        parsed_depth = 2
    clamped_depth = max(1, min(parsed_depth, 6))
    data_js = json_for_script(
        {
            "nodes": graph.nodes,
            "unresolved": graph.unresolved,
            "edges": [asdict(e) for e in graph.edges],
            "page_tags": graph.page_tags,
            "focus": focus,
            "depth": clamped_depth,
        }
    )
    # None when there's no local-graph scope (fallback list shows
    # everything, same as the canvas showing everything); a set of exactly
    # the node ids the canvas's own computeFocusSet() would show otherwise
    # -- see _local_graph_node_set's docstring for why this needs its own
    # server-side BFS rather than just reusing the client JS's.
    local_node_set = _local_graph_node_set(graph, focus, clamped_depth) if focus is not None else None
    # Scoped to `local_node_set` when a focus/local graph is active -- found
    # auditing this in round 38: the canvas (via computeFocusSet()), the
    # accessible fallback list (via _local_graph_node_set()/in_local_scope()
    # above), and the "Local graph around X" banner right below were all
    # carefully scoped to the local neighborhood across many prior audit
    # rounds -- but this summary line was never included in that scoping,
    # so a user following a page's "Local graph" link (or a shared
    # `?focus=...&depth=...` URL) saw a canvas/list showing a handful of
    # nodes while the text directly above it claimed the WHOLE wiki's
    # page/link/unresolved counts, misleading about how large the
    # currently-displayed graph actually is. An edge only counts as
    # "within scope" when BOTH endpoints are (matching exactly what the
    # canvas itself draws -- see _GRAPH_SCRIPT's own refreshVisibility(),
    # which hides an edge the moment either endpoint is hidden).
    if local_node_set is not None:
        pages_count = len(local_node_set & set(graph.nodes))
        unresolved_count = len(local_node_set & set(graph.unresolved))
        edges_count = sum(1 for e in graph.edges if e.source in local_node_set and e.target in local_node_set)
    else:
        pages_count = len(graph.nodes)
        unresolved_count = len(graph.unresolved)
        edges_count = len(graph.edges)
    unresolved_note = f" · {unresolved_count} not created yet" if unresolved_count else ""
    focus_banner = ""
    if focus is not None:
        focus_banner = f"""
<p class="graph-focus-banner">Local graph around <strong>{escape(focus)}</strong>
  · <a href="/graph-page">Full graph</a></p>
"""
    body = f"""
<h1>Graph</h1>
<p class="meta">{pages_count} pages · {edges_count} links{unresolved_note}</p>
{focus_banner}
<div class="graph-legend">
  <span><i class="dot"></i> existing page</span>
  <span><i class="dot unresolved"></i> not created yet</span>
  <span><i class="dot tag"></i> tag</span>
</div>
<div class="graph-toolbar">
  <label class="sr-only" for="graph-search">Filter graph nodes by name</label>
  <input type="text" id="graph-search" placeholder="Filter by name…" autocomplete="off">
  <label><input type="checkbox" id="graph-show-tags"> Show tags</label>
  <label><input type="checkbox" id="graph-hide-orphans"> Hide orphans</label>
  <span class="graph-slider">
    <label for="graph-repel">Repel</label>
    <input type="range" id="graph-repel" min="50000" max="1000000" step="25000" value="400000">
  </span>
  <span class="graph-slider">
    <label for="graph-link-dist">Link distance</label>
    <input type="range" id="graph-link-dist" min="20" max="250" step="10" value="90">
  </span>
  <span class="graph-slider" id="graph-depth-control" style="display: none">
    <label id="graph-depth-label">Depth</label>
    <button type="button" id="graph-depth-down" aria-label="Decrease depth">&minus;</button>
    <span id="graph-depth-value" role="status" aria-live="polite" aria-labelledby="graph-depth-label"></span>
    <button type="button" id="graph-depth-up" aria-label="Increase depth">+</button>
  </span>
  <button type="button" id="graph-fit">Fit</button>
</div>
<div id="graph-cy" class="wiki-graph" role="img"
     aria-label="Link graph -- see the list view below for a keyboard-accessible equivalent"></div>
{_graph_fallback_list_html(graph, local_node_set)}
<script src="/static/vendor/cytoscape.min.js"></script>
<script>
const GRAPH_DATA = {data_js};
</script>
<script>{_GRAPH_SCRIPT}</script>
"""
    return HTMLResponse(page_shell("Graph", body, sidebar=_sidebar_html(storage)))
