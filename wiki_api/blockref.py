"""Obsidian-style block references (`^block-id`, linked via `[[Page#^block-id]]`)
as a mistune `before_render_hook` — the same extension point
`mistune.toc.add_toc_hook` uses for heading IDs (see render.py), just
applied to paragraph blocks instead of headings.

Scope: **paragraphs only** (including a paragraph that is a loose list
item's content — those stay token type `"paragraph"`). A *tight* list item
(no blank line between items — the more common list style) has its content
folded into a bare `"block_text"` token with no wrapping element at all
(that's the whole point of "tight" list rendering per CommonMark — no
`<p>` inside `<li>`), so there's no natural place to hang an `id` without
introducing an element that wasn't there before. Supporting block
references there is a real, separate follow-up, not handled here — this
covers the overwhelmingly common case (referencing a paragraph of prose)
without that added complexity. (Pinned by
test_tight_list_item_block_reference_marker_is_not_assigned_an_id, since
this depends on mistune's internal token-retyping order, not anything this
codebase controls — see that test.)

Why a hook instead of a regular block/inline plugin: block references
aren't a *new syntax* mistune needs to recognize — a trailing `^block-id`
is just plain text at the tail of an already-fully-parsed paragraph. The
work here is entirely "find it in already-parsed token text, strip it,
assign an id" — exactly the shape `before_render_hooks` exist for (see
mistune.toc.add_toc_hook's `toc_hook`), run after block parsing but before
inline parsing/rendering converts each token's raw `text` into `children`.

`used_ids` (a `set[str]`, threaded in from render.py — see `unique_id` in
markup.py) is shared with the heading-id generator: headings and block
references mint `id` attributes into the same HTML document, and render.py
registers this plugin *after* `add_toc_hook`, so headings claim a
contested id first on a collision (a `[[Page#Heading]]` wikilink should
reliably land on the actual heading, not on a paragraph whose block-id
happens to match its slug) — see render.py's `build_markdown` for exactly
where that ordering is pinned.
"""

import re
from html import escape as escape_text

from mistune import HTMLRenderer
from mistune.core import BlockState
from mistune.markdown import Markdown

from wiki_api.markup import unique_id

_BLOCK_ID_RE = re.compile(r"(?:^|\s)\^([A-Za-z0-9][\w-]*)$")


def _strip_block_id(text: str) -> tuple[str, str | None]:
    """Splits a trailing `^block-id` off `text`, if present.

    Matches against the right-stripped text so a trailing newline (which
    every paragraph's raw text ends with) doesn't hide the marker, but
    slices against the *original* `text` so any such trailing whitespace is
    preserved in the returned text rather than silently eaten. The `(?:^|\\s)`
    prefix means a caret glued directly to other content (inside a code
    span, right after a closing `)`/`]`, etc.) is never mistaken for a
    marker — only one preceded by whitespace or at the very start of the
    block counts.
    """
    stripped = text.rstrip()
    m = _BLOCK_ID_RE.search(stripped)
    if m is None:
        return text, None
    return text[: m.start()] + text[len(stripped) :], m.group(1)


def _walk_paragraphs(tokens: list[dict], used_ids: set[str]) -> None:
    for tok in tokens:
        if tok["type"] == "paragraph" and "text" in tok:
            new_text, block_id = _strip_block_id(tok["text"])
            if block_id:
                tok["text"] = new_text
                tok.setdefault("attrs", {})["id"] = unique_id(block_id, used_ids)
        if "children" in tok:
            _walk_paragraphs(tok["children"], used_ids)


def blockref(used_ids: set[str]):
    """Plugin factory, not a plain plugin function — parameterized by
    `used_ids`, the *same* set render.py's heading-id generator writes into
    (see module docstring for why, and why registration order matters).
    """

    def plugin(md: Markdown) -> None:
        def hook(md: Markdown, state: BlockState) -> None:
            _walk_paragraphs(state.tokens, used_ids)

        md.before_render_hooks.append(hook)

    return plugin


class BlockRefHTMLRenderer(HTMLRenderer):
    """Subclasses `HTMLRenderer` rather than using the usual
    `renderer.register()` plugin pattern, because `paragraph` is a name
    `HTMLRenderer` already defines natively: `BaseRenderer._get_method`
    (mistune/core.py) always prefers an existing class method over anything
    registered via `.register()` for the *same* name — `register()` only
    reaches its fallback path for token types with no pre-existing built-in
    method (which is why callout.py's `render_callout`, an entirely new
    token type, works fine via `.register()`, but overriding `paragraph`
    this way silently doesn't — it raises `TypeError: paragraph() got an
    unexpected keyword argument 'id'` the first time a block-id is found).
    This mirrors how mistune's own `heading` method already accepts an
    `id` kwarg: extending `paragraph` to do the same is a real subclass
    override, matching the pattern mistune uses internally, not a new one.
    """

    def paragraph(self, text: str, id: str | None = None) -> str:  # noqa: A002 -- matches heading()'s own `id` kwarg naming
        if id:
            return f'<p id="{escape_text(id)}">{text}</p>\n'
        return f"<p>{text}</p>\n"
