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
as a normal blockquote's does. An UNKNOWN `type` falls back to the generic
"note" style (lowercased for the CSS class either way) — but only if it is
a type at all: `CALLOUT_MARKER` requires a Unicode letter first, then word
characters, combining marks or `-`, so `[!2fa]`, `[!_internal]`,
`[!my note]` and `[!note.v2]` are not callouts with a fallback style, they
are not callouts at all — the marker fails to match, `parse_callout` never
runs, and the raw `[!type]` text is left visible inside a plain
`<blockquote>`. Corrected in round 47; this line used to say `type` is
"free text", as docs/SPEC.md §5.3.2 still does, and the comment on
`CALLOUT_MARKER` below reads that wording as the contract two earlier
rounds' fixes were measured against.

Known simplification: the title line itself is HTML-escaped as plain text,
not run through inline markdown — so `> [!note] **Bold**` shows literal
`**Bold**` in the title. Fine for a POC; revisit if it turns out to matter.
"""

import re
from html import escape
from re import Match
from typing import TYPE_CHECKING

from mistune import list_parser

from wiki_api import markup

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
#
# The type's first-char class is `[^\W\d_]` ("a word character that's
# neither a digit nor underscore"), not `[A-Za-z]` -- the latter silently
# failed to recognize a callout at all (not just style it as "unknown" --
# CALLOUT_MARKER not matching means parse_callout() is never even called,
# so the whole block falls through to a bare blockquote with the literal
# "[!노트]" marker left in the text) whenever the type's first character
# was a non-ASCII letter, e.g. Korean (found auditing this in round 10:
# the identical first-char-class bug, and the identical fix, already
# applied in this same codebase to markup.py's `_TAG_RE` -- see its
# comment citing `#버그`/`#진행중` -- and blockref.py's `_BLOCK_ID_RE` --
# citing `^버그` -- both motivated by this wiki's actual Korean content,
# but never carried over here). docs/SPEC.md §5.3.2 explicitly documents
# that callout-type parsing "accepts free text" with unknown types just
# falling back to note styling -- this class violated that for any
# non-ASCII-first-letter type, contradicting the project's own stated
# design.
#
# `markup.COMBINING_MARK_CHAR_CLASS_RANGES` (EVERY Unicode Mark-category
# codepoint, not just the Combining Diacritical Marks block) added to the
# type-body character class alongside `\w` -- `\w` alone doesn't match a
# Unicode combining mark (category Mn/Mc/Me) at all, so a callout type
# ending in an NFD-decomposed accented character (e.g. `[!cafe]` with the
# final letter as a base letter + a separate combining acute accent) used
# to make this whole marker regex fail to match at all: `[\w-]*` couldn't
# consume the combining mark, leaving it sitting right before the
# required literal `]`, which then can't match either -- so the ENTIRE
# callout fell back to a plain blockquote with the raw, unrendered
# "[!cafe] Title" marker text (accent and all) leaked as visible page
# content, the exact same failure mode round 10's fix above already
# closed for the first-character-class case (found auditing this in
# round 21; unlike blockref.py's `_BLOCK_ID_RE`/markup.py's `_TAG_RE`,
# this pattern's required trailing `\]` literal means the simpler "match
# now, extend past combining marks after the fact" approach those two use
# doesn't apply here -- the regex itself has to be able to reach past the
# combining mark to find `]` in the first place). Round 21's own fix only
# covered `\u0300-\u036f` (Latin/Greek/Cyrillic combining marks) -- real,
# but incomplete: it silently missed Devanagari matras, Thai vowel/tone
# marks, Arabic Tashkeel, Hebrew nikud, and every other script's own
# combining marks (found auditing this in round 25) -- see
# `markup._build_combining_mark_char_class_ranges()`'s own docstring for
# why the full set is derived programmatically from `unicodedata` rather
# than hand-transcribed.
CALLOUT_MARKER = (
    r"^ {0,3}>[ \t]?\[!(?P<callout_type>[^\W\d_][\w" + markup.COMBINING_MARK_CHAR_CLASS_RANGES + r"-]*)\]"
    r"(?P<callout_fold>[+-]?)(?P<callout_title>[^\n]*)$"
)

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
# First-char class kept in sync with CALLOUT_MARKER's own -- see that
# pattern's comment for why `[^\W\d_]`, not `[A-Za-z]`. The
# `markup.COMBINING_MARK_CHAR_CLASS_RANGES` addition is kept in sync with
# it too, for the same combining-mark reason (rounds 21/25) -- this is
# the pattern parse_callout() actually re-matches against to extract the
# type/fold/title groups, so a mismatch here would silently re-break the
# exact case CALLOUT_MARKER's own fix exists for, even with
# CALLOUT_MARKER itself matching correctly.
_CALLOUT_HEAD_RE = re.compile(
    r"^[ \t]*\[!(?P<type>[^\W\d_][\w"
    + markup.COMBINING_MARK_CHAR_CLASS_RANGES
    + r"-]*)\](?P<fold>[+-]?)(?P<title>[^\n]*)"
)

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
    # `.strip(" \t\n\r\f\v")` -- the explicit ASCII whitespace set, not the
    # bare `.strip()` this originally shipped with -- for the identical
    # reason blockref.py's BlockRefHTMLRenderer.paragraph() was fixed in
    # round 9: Python's default `str.strip()` treats every Unicode
    # category-Zs space (NBSP U+00A0, IDEOGRAPHIC SPACE U+3000, etc.) as
    # blank too, not just ASCII whitespace. A title consisting of exactly
    # one of those is real, intentionally-typed content, but the bare
    # `.strip()` reduced it to an empty string, silently discarding it in
    # favor of the type-derived fallback label (see render_callout()'s
    # `label = escape(title) if title else ...`) -- found auditing this in
    # round 11, the same bug pattern round 9 already fixed one file over.
    title = head.group("title").strip(" \t\n\r\f\v")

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


def _title_case_type_label(text: str) -> str:
    """Capitalizes only the first letter of each whitespace-separated word
    -- not every letter following ANY non-alphabetic character the way
    Python's `str.title()` does.

    Only ever called on `callout_type` (already all-lowercase by the time
    it gets here -- see `parse_callout`'s `.lower()`), so this is just
    "uppercase the first letter of each word", not real title-casing of
    pre-existing mixed case. `str.title()` capitalizes after every digit
    too, not just after a whitespace/punctuation word break -- so an
    unknown callout type containing a digit immediately followed by a
    letter (a plausible custom type CALLOUT_MARKER's `[\\w-]*` type-body
    class allows, e.g. a version/iteration marker like `v2beta`) rendered
    as a garbled "V2Beta" instead of the intended "V2beta" (found auditing
    this in round 13: `render_page_html('> [!v2beta]\\n> body\\n', ...)`
    produced exactly that).
    """
    return " ".join(word[:1].upper() + word[1:] for word in text.split())


def render_callout(renderer: "HTMLRenderer", text: str, callout_type: str, fold: str, title: str) -> str:
    css_type = callout_type if callout_type in _KNOWN_TYPES else "note"
    label = escape(title) if title else escape(_title_case_type_label(callout_type.replace("-", " ").replace("_", " ")))
    body_html = f'<div class="callout-body">{text}</div>'
    if fold:
        open_attr = " open" if fold == "+" else ""
        return (
            f'<details class="callout callout-{css_type}"{open_attr}>'
            f'<summary class="callout-title">{label}</summary>{body_html}</details>'
        )
    return f'<div class="callout callout-{css_type}"><div class="callout-title">{label}</div>{body_html}</div>'


def _patch_list_break_rules() -> None:
    """Makes a callout able to interrupt/follow a list, the same way a plain
    blockquote already can.

    Registering "callout" into `block.rules`/`block_quote_rules`/`list_rules`
    (below) is *not* sufficient on its own: whether a following line ends a
    list item's lazy continuation is decided by a separate, private mistune
    function, `list_parser._get_list_break_rules()`, which returns a
    hardcoded name list (`thematic_break`, `fenced_code`, `atx_heading`,
    `block_quote`, `block_html`, `list`) — not derived from `block.rules` at
    all, and with no plugin hook to extend it. Since a callout's first line
    (`> [!note] ...`) also matches mistune's own `block_quote` pattern (it's
    just "starts with `>`"), that hardcoded list matched it as a *plain*
    block_quote and dispatched straight to mistune's built-in blockquote
    parser — bypassing the "callout" rule (and its `before="block_quote"`
    priority) entirely. Concretely, this made every callout placed directly
    after a list (even across a blank line) silently render as a bare
    `<blockquote>` with a literal `[!type]` line, instead of a styled
    callout — caught while auditing this project's own wiki content, not by
    a test, which is exactly the kind of silent-degradation bug a plugin
    author would otherwise never notice (see test_render.py's regression
    test for the repro).

    Monkeypatching this private function is exactly the kind of thing to
    avoid in normal code, but there's no supported extension point for it —
    forking mistune's list parser for one rule would be far more invasive.

    Correcting an earlier version of this docstring (found auditing this in
    round 37): despite what it used to claim, this is NOT applied once at
    module import — `callout(md)` (and therefore this function) runs on
    every single call to `build_markdown()`, i.e. on every page render, the
    same as render.py's `_patch_inline_fast_trigger_chars()` (see that
    function's own docstring), since this project has no render cache and
    builds a fresh `Markdown` instance per render. What actually happens
    once is the underlying MUTATION: the `_callout_patched` guard below
    makes `list_parser._get_list_break_rules` get monkeypatched on the
    first call across the process's lifetime and become a fast, immediate
    no-op on every call after that — an idempotent "patch if not already
    patched" check, not a one-time call site. It only touches behavior for
    `Markdown` instances that actually registered "callout" (checked
    per-call via `block.specification`), so it is a no-op for any other
    mistune user in the same process regardless.

    This check-then-act (read the guard attribute, then conditionally
    assign a new function object) has no lock around it, unlike essentially
    every other piece of shared mutable state this project touches (see
    e.g. storage/local.py's per-page lock table) — deliberately, not as an
    oversight: two request-handling threads racing here can, at worst, both
    observe the not-yet-patched guard, both build an equivalent `_patched`
    closure over the same original `list_parser._get_list_break_rules`, and
    both assign it — CPython's GIL makes each individual attribute
    assignment atomic, so there's no torn/partial state either thread could
    observe, and the two closures are behaviorally identical (same
    `original`, same logic), so whichever assignment "wins" the race
    produces the exact same final behavior. The only real cost of the race
    is one redundant, harmless function-object allocation — not worth a
    lock.
    """
    if getattr(list_parser._get_list_break_rules, "_callout_patched", False):
        return  # already patched -- the common case on every render after the first

    original = list_parser._get_list_break_rules

    def _patched(block: "BlockParser") -> list[str]:
        rules = original(block)
        if "callout" in block.specification and "callout" not in rules:
            # Must come *before* "block_quote" in the list: the compiled
            # break-scan regex ORs every rule's pattern together in list
            # order, and a callout's marker line matches both patterns, so
            # whichever name appears first in the alternation wins the match.
            rules.insert(rules.index("block_quote"), "callout")
        return rules

    _patched._callout_patched = True  # type: ignore[attr-defined]
    list_parser._get_list_break_rules = _patched


def callout(md: "Markdown") -> None:
    md.block.register("callout", CALLOUT_MARKER, parse_callout, before="block_quote")
    # Also enable callouts *inside* a blockquote/list item/another callout —
    # mistune's block-quote and list rule sets are separate from the
    # top-level document rule set (register() above only touches the
    # latter), mirroring how mistune's own `table_in_quote`/`table_in_list`
    # plugins extend table support the same way.
    md.block.insert_rule(md.block.block_quote_rules, "callout", before="block_quote")
    md.block.insert_rule(md.block.list_rules, "callout", before="block_quote")
    _patch_list_break_rules()
    if md.renderer and md.renderer.NAME == "html":
        md.renderer.register("callout", render_callout)
