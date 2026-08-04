"""Renders page markdown to HTML: GFM basics (Tier 1), Obsidian callouts
(Tier 2.5, callout.py), and Obsidian wikilinks/embeds/tags/comments
(Tier 2, this file) — see docs/POC_SPEC.md §5.3 for the tier breakdown.

Wikilinks/embeds/tags are mistune *inline plugins*, not regex substitutions
over raw text — see markup.py's module docstring for why that distinction
is a correctness requirement (code fences), not a style choice.

A fresh `mistune.Markdown` instance is built on every call to
`render_page_html()`, closing the wikilink/embed renderers over that call's
`known_paths` snapshot (needed to resolve `[[Page Name]]` to a real page
path/URL, and to style links to not-yet-created pages differently). This is
simpler and more obviously correct than threading context through
mistune's shared parser state, at the cost of rebuilding a small set of
regexes per render — a non-issue at POC scale/traffic; see the module's
performance note if that stops being true.

Known limitation: `[[Target|Display]]` (the pipe-display-text form) inside
a GFM table cell breaks the table. mistune's table plugin splits a row into
cells on every unescaped `|` at the *block* level, before wikilinks are
even inline-parsed, so the pipe meant to separate a wikilink's display text
gets misread as a cell boundary and the whole row falls back to literal
paragraph text (see test_render.py's
test_wikilink_pipe_display_breaks_table_cell — a pinning test, not a
regression guard, since this isn't fixed). GFM's own escape (backslash
before the pipe) avoids
the cell-split but isn't wired up on the wikilink side either (it ends up
inside the resolved target instead of being stripped), so there's no clean
workaround today beyond avoiding `|Display` text inside table cells. Fixing
this properly means making the wikilink inline plugin aware of table-cell
boundaries, which mistune's architecture doesn't offer a clean hook for —
disproportionate effort for a POC; revisit if it turns out to matter.
"""

from __future__ import annotations

import re
from html import escape
from urllib.parse import quote

import mistune
from mistune.plugins.math import math_in_list, math_in_quote
from mistune.toc import add_toc_hook

from wiki_api.blockref import BlockRefHTMLRenderer, blockref
from wiki_api.callout import callout
from wiki_api.markup import resolve_target_path, unique_id

# "math" renders $inline$/$$block$$ math wrapped in \(...\)/$$...$$ delimiters
# (already HTML-escaped by mistune itself — no new Python dependency), left
# for a client-side renderer to pick up; see templates.katex_head() and
# views.py's conditional injection of the KaTeX CDN tags.
_GFM_PLUGINS = ("table", "strikethrough", "task_lists", "footnotes", "mark", "math")

_WIKILINK_PATTERN = r"(?<!!)\[\[(?P<wl_target>[^\]|#]+)(?:#(?P<wl_heading>[^\]|]+))?(?:\|(?P<wl_display>[^\]]+))?\]\]"
_EMBED_PATTERN = r"!\[\[(?P<em_target>[^\]|#]+)(?:#(?P<em_heading>[^\]|]+))?(?:\|(?P<em_display>[^\]]+))?\]\]"
_TAG_PATTERN = r"(?<!\S)#(?P<tag_name>[A-Za-z][\w/-]*)"
_COMMENT_PATTERN = r"%%(?P<comment_text>[^\n]*?)%%"

_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif")

_SLUG_STRIP_RE = re.compile(r"[*_`~\[\]()#]")
_SLUG_NONWORD_RE = re.compile(r"[^\w\s-]")
_SLUG_WS_RE = re.compile(r"[\s_-]+")


def slugify_heading(text: str) -> str:
    """Same slug algorithm used for both heading `id`s and `[[Page#Heading]]`
    link targets, so the two always agree. Heading text may still contain
    raw markdown emphasis markers at the point this runs (see
    mistune.toc.add_toc_hook's timing) — stripped out first on a best-effort
    basis rather than fully re-parsed, which is enough to produce a stable,
    readable slug even if it doesn't perfectly mirror inline parsing."""
    text = _SLUG_STRIP_RE.sub("", text)
    text = _SLUG_NONWORD_RE.sub("", text).strip().lower()
    return _SLUG_WS_RE.sub("-", text).strip("-")


def _make_heading_id_fn(used_ids: set[str]):
    """Returns a `heading_id(token, index)` callback for one render call.

    mistune.toc.add_toc_hook only auto-dedupes *its own* default numbered
    ids (`toc_1`, `toc_2`, ...) — passing a custom `heading_id` callback (as
    we do, for slug-based ids) opts out of that, silently: two headings
    with the same text otherwise both get the exact same `id`, which is
    invalid HTML and breaks anchor links deterministically picking the
    first one.

    `used_ids` is shared with `blockref.blockref()` (see its docstring, and
    `markup.unique_id`, which does the actual dedup): headings and block
    references both mint `id` attributes into the same document, so they
    need to dedupe against each other too, not just within their own kind
    — a `## intro` heading and a `^intro` block reference wanting the same
    id has to resolve to two distinct ids, not two identical ones. This
    function is registered with mistune *before* `blockref`'s hook (see
    `build_markdown`), so on a collision the heading always claims the
    bare id — a `[[Page#Heading]]` wikilink should reliably land on the
    actual heading, not on a paragraph whose block-id happens to match.
    """

    def heading_id(token: dict, index: int) -> str:
        slug = slugify_heading(token.get("text", "")) or f"section-{index + 1}"
        return unique_id(slug, used_ids)

    return heading_id


# -- wikilink / embed / tag / comment inline plugins -------------------------


def _parse_wikilink(inline, m, state) -> int:
    state.append_token(
        {
            "type": "wikilink",
            "attrs": {
                "target": m.group("wl_target").strip(),
                "heading": (m.group("wl_heading") or "").strip(),
                "display": (m.group("wl_display") or "").strip(),
            },
        },
    )
    return m.end()


def _parse_embed(inline, m, state) -> int:
    state.append_token(
        {
            "type": "wikiembed",
            "attrs": {
                "target": m.group("em_target").strip(),
                "heading": (m.group("em_heading") or "").strip(),
                "display": (m.group("em_display") or "").strip(),
            },
        },
    )
    return m.end()


def _parse_tag(inline, m, state) -> int:
    state.append_token({"type": "wikitag", "attrs": {"tag": m.group("tag_name")}})
    return m.end()


def _parse_comment(inline, m, state) -> int:
    # No token appended: the %%...%% span is consumed and simply produces
    # no output, which is all an Obsidian comment needs to do.
    return m.end()


def _make_wikilink_renderer(known_paths: list[str]):
    def render_wikilink(renderer, target: str, heading: str, display: str) -> str:
        label = escape(display) if display else escape(f"{target}#{heading}" if heading else target)
        resolved = resolve_target_path(target, known_paths)
        if resolved is None:
            href = f"/wiki/{quote(target)}.md"
            return f'<a class="wikilink wikilink-new" href="{escape(href)}" title="Page not created yet">{label}</a>'
        href = f"/wiki/{quote(resolved)}"
        if heading.startswith("^"):
            # Block reference ([[Page#^block-id]]), not a heading. Used
            # verbatim (no slugify) -- block IDs are already a restricted,
            # URL-safe charset (see blockref.py's _BLOCK_ID_RE) and, unlike
            # headings, are exactly what blockref.py assigns as the `id`
            # attribute on the referenced paragraph, so this must match it
            # byte-for-byte rather than being independently normalized.
            href += f"#{quote(heading[1:])}"
        elif heading:
            href += f"#{quote(slugify_heading(heading))}"
        return f'<a class="wikilink" href="{escape(href)}">{label}</a>'

    return render_wikilink


def _make_embed_renderer(known_paths: list[str]):
    def render_embed(renderer, target: str, heading: str, display: str) -> str:
        if target.lower().endswith(_IMAGE_EXTENSIONS):
            alt = escape(display or target)
            return f'<img class="wiki-embed-image" src="/assets/{quote(target)}" alt="{alt}">'
        # Note transclusion is deliberately NOT recursively rendered here
        # (see docs/POC_SPEC.md §5.1's "Tier 2" note on embeds) -- doing
        # that correctly needs cycle detection across the whole embed
        # graph, which is real, non-trivial scope. This renders a clearly
        # labeled link instead; follow it to read the embedded note.
        #
        # Inline-safe markup only (<span>, not <div>): this plugin is
        # registered on the *inline* parser, so it can render anywhere
        # inline content can appear -- inside a paragraph, a table cell, a
        # list item, etc. A block-level element here would end up nested
        # inside whatever <p> (or similar) wraps it, which is invalid HTML
        # and makes browsers close the wrapper early in unexpected places.
        resolved = resolve_target_path(target, known_paths)
        label = escape(display or target)
        href = f"/wiki/{quote(resolved)}" if resolved else f"/wiki/{quote(target)}.md"
        return f'<span class="wiki-embed-note">↳ embeds <a href="{escape(href)}">{label}</a></span>'

    return render_embed


def render_tag(renderer, tag: str) -> str:
    return f'<a class="wikitag" href="/tags/{quote(tag)}">#{escape(tag)}</a>'


def build_markdown(known_paths: list[str]) -> mistune.Markdown:
    """Builds a `mistune.Markdown` for one render call. See the module
    docstring for why this is built fresh per call rather than cached."""

    def wikilink_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikilink", _WIKILINK_PATTERN, _parse_wikilink, before="link")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register("wikilink", _make_wikilink_renderer(known_paths))

    def embed_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikiembed", _EMBED_PATTERN, _parse_embed, before="link")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register("wikiembed", _make_embed_renderer(known_paths))

    def tag_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikitag", _TAG_PATTERN, _parse_tag, before="link")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register("wikitag", render_tag)

    def comment_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikicomment", _COMMENT_PATTERN, _parse_comment, before="link")

    # Shared between the heading-id generator and blockref's plugin (see
    # both docstrings, and markup.unique_id) so headings and block
    # references dedupe `id` attributes against each other, not just within
    # their own kind.
    used_ids: set[str] = set()

    md = mistune.create_markdown(
        # BlockRefHTMLRenderer, not the default "html" -> HTMLRenderer(escape=True)
        # shorthand: blockref.py's paragraph-id support needs a real subclass
        # override (see its docstring for why `renderer.register()` can't do
        # this for a token type HTMLRenderer already has a method for).
        renderer=BlockRefHTMLRenderer(escape=True),
        plugins=[
            *_GFM_PLUGINS,
            math_in_quote,
            math_in_list,
            callout,
            wikilink_plugin,
            embed_plugin,
            tag_plugin,
            comment_plugin,
        ],
    )
    # Order matters here, not just for readability: before_render_hooks run
    # in registration order (mistune.Markdown.parse), and that order — not
    # document order — decides who wins a contested id. add_toc_hook (and
    # therefore heading ids) is registered first on purpose, so blockref's
    # hook (registered after) only ever claims a bare slug that headings
    # didn't already take — see _make_heading_id_fn's docstring.
    add_toc_hook(md, heading_id=_make_heading_id_fn(used_ids))
    blockref(used_ids)(md)
    return md


def render_page_html(body: str, known_paths: list[str]) -> str:
    """Renders a page's markdown *body* (frontmatter already split off via
    `markup.split_frontmatter`) to HTML. `known_paths` should be every page
    path in the wiki (e.g. `LocalFileStorage.list_page_paths()`), used to
    resolve wikilink targets."""
    md = build_markdown(known_paths)
    return md(body)
