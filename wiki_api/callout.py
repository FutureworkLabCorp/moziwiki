"""Obsidian-style callouts (`> [!note] Title`) as a mistune block plugin.

This is deliberately implemented as a real mistune grammar rule (registered
via `md.block.register(...)`, modeled directly on mistune's own
`parse_block_quote`) rather than as HTML-string surgery on top of the
default blockquote renderer. mistune's HTML renderer only hands a
registered `block_quote` render function the already-rendered inner HTML
text, not the raw tokens — regexing `[!note]` back out of rendered HTML
(escaped entities, arbitrary nested inline markup in the marker line, etc.)
would be exactly the kind of fragile string-surgery this project's own
review process (see GPC-188) has already flagged elsewhere. Working at the
grammar level means a callout is parsed once, correctly, alongside every
other block type.

Supported: `> [!type] Title`, `> [!type]+ Title` (default-open, foldable via
a native `<details>` — no JS needed) and `> [!type]- Title` (default-closed
foldable). Nested content (multiple paragraphs, lists, etc.) works the same
as a normal blockquote's does. `type` is free text (lowercased for the CSS
class); unknown types fall back to the generic "note" style.

Known simplification: the title line itself is HTML-escaped as plain text,
not run through inline markdown — so `> [!note] **Bold**` shows literal
`**Bold**` in the title. Fine for a POC; revisit if it turns out to matter.
"""

import re
from html import escape
from re import Match
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mistune.block_parser import BlockParser
    from mistune.core import BlockState
    from mistune.markdown import Markdown
    from mistune.renderers.html import HTMLRenderer

# Detects the *first line* of a blockquote that opens a callout, e.g.
# "> [!warning]+ Careful". Registered with `before="block_quote"` so it's
# tried first in mistune's rule alternation; a plain "> quote" line simply
# doesn't match this pattern and falls through to the normal blockquote
# rule right after it, unaffected.
#
# Group names are prefixed (callout_*) because mistune merges every
# registered rule's pattern into one big alternation regex — group names
# must be unique across ALL rules, not just this one (mirrors how
# mistune's own built-ins use rule-prefixed names like `quote_1`, `atx_1`).
CALLOUT_MARKER = r"^ {0,3}>[ \t]?\[!(?P<callout_type>[A-Za-z][\w-]*)\](?P<callout_fold>[+-]?)(?P<callout_title>[^\n]*)$"

# Same shape as CALLOUT_MARKER's tail, re-matched against just the first
# line of the already-extracted blockquote body (see parse_callout) so the
# "where does the title end and the body begin" offset math is computed
# against the one string we're actually slicing, instead of mixing
# coordinates from two different Match objects.
#
# Leading whitespace is deliberately tolerant (`[ \t]*`, not anchored tight
# to `[!`) even though CALLOUT_MARKER only ever allows at most one space or
# tab there: mistune's own extract_block_quote() reconstructs this line
# through its own tab-expansion + single-space-trim logic (see
# _parse_block_quote_line/_BLOCK_QUOTE_TRIM in mistune's block_parser.py),
# which for a *tab* between '>' and '[!' leaves residual spaces behind
# (empirically: 2) rather than exactly zero or one. Matching that residue
# exactly would mean depending on mistune's internal tab-expansion width —
# tolerating any leading run of spaces/tabs sidesteps that entirely, and a
# hard failure to match here previously crashed rendering with an unhandled
# AssertionError for any callout whose marker line used a tab.
_CALLOUT_HEAD_RE = re.compile(r"^[ \t]*\[!(?P<type>[A-Za-z][\w-]*)\](?P<fold>[+-]?)(?P<title>[^\n]*)")

_KNOWN_TYPES = {
    "note", "abstract", "info", "tip", "success", "question",
    "warning", "failure", "danger", "bug", "example", "quote", "todo",
}  # fmt: skip


def parse_callout(block: "BlockParser", m: Match[str], state: "BlockState") -> int | None:
    # extract_block_quote() consumes every following "> ..." line (and any
    # lazily-continued lines) the exact same way parse_block_quote does —
    # we're reusing mistune's own extraction logic, not reimplementing it.
    text, end_pos, lazy_line_starts = block.extract_block_quote(m, state)

    first_line, sep, body = text.partition("\n")
    head = _CALLOUT_HEAD_RE.match(first_line)
    # The block-level CALLOUT_MARKER regex already required this exact shape
    # on the first line to dispatch here at all, so this always matches;
    # asserting (rather than silently falling back) surfaces a bug loudly if
    # that assumption is ever broken by a future edit to either pattern.
    assert head is not None, f"callout marker line didn't match on re-parse: {first_line!r}"  # noqa: S101

    callout_type = head.group("type").lower()
    fold = head.group("fold")
    title = head.group("title").strip()

    # lazy_line_starts holds offsets into the *original* `text`; we sliced
    # the first line off to get `body`, so shift them to match.
    offset = len(first_line) + len(sep)
    body_lazy_line_starts = {s - offset for s in lazy_line_starts if s >= offset}

    child = state.child_state(body, lazy_line_starts=body_lazy_line_starts)
    if state.depth() >= block.max_nested_level - 1:
        rules = [r for r in block.block_quote_rules if r not in ("block_quote", "callout", "list")]
    else:
        rules = block.block_quote_rules
    block.parse(child, rules)

    token = {
        "type": "callout",
        "children": child.tokens,
        "attrs": {"callout_type": callout_type, "fold": fold, "title": title},
    }
    if end_pos:
        state.prepend_token(token)
        return end_pos
    state.append_token(token)
    return state.cursor


def render_callout(renderer: "HTMLRenderer", text: str, callout_type: str, fold: str, title: str) -> str:
    css_type = callout_type if callout_type in _KNOWN_TYPES else "note"
    label = escape(title) if title else escape(callout_type.replace("-", " ").replace("_", " ").title())
    body_html = f'<div class="callout-body">{text}</div>'
    if fold:
        open_attr = " open" if fold == "+" else ""
        return (
            f'<details class="callout callout-{css_type}"{open_attr}>'
            f'<summary class="callout-title">{label}</summary>{body_html}</details>'
        )
    return f'<div class="callout callout-{css_type}"><div class="callout-title">{label}</div>{body_html}</div>'


def callout(md: "Markdown") -> None:
    md.block.register("callout", CALLOUT_MARKER, parse_callout, before="block_quote")
    # Also enable callouts *inside* a blockquote/list item/another callout —
    # mistune's block-quote and list rule sets are separate from the
    # top-level document rule set (register() above only touches the
    # latter), mirroring how mistune's own `table_in_quote`/`table_in_list`
    # plugins extend table support the same way.
    md.block.insert_rule(md.block.block_quote_rules, "callout", before="block_quote")
    md.block.insert_rule(md.block.list_rules, "callout", before="block_quote")
    if md.renderer and md.renderer.NAME == "html":
        md.renderer.register("callout", render_callout)
