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

A second, structurally different gap of the same shape: a `^block-id`
marker (or a heading) written *inside a footnote definition*
(`[^1]: text ^block-id`) is never processed by this hook, or by
render.py's heading-id hook (`_make_heading_id_hook`) either — the
marker/heading is left completely literal in the rendered footnote item,
un-id'd. Root cause isn't token-walk coverage
(`_walk_paragraphs` never even gets the chance to
walk footnote content): mistune's own `footnotes` plugin
(`mistune/plugins/footnotes.py`) builds footnote-item tokens and renders
them via `md.render_state()` on a *brand-new* `BlockState`, from an
`after_render_hook` (`md_footnotes_hook`) — which runs strictly after
every `before_render_hook` (where both this plugin's `hook` above and
render.py's heading-id hook are registered) has already finished, on the
*original* `state.tokens`, which never contained the footnote tokens to begin with
(those only get token-ized later, inside `md_footnotes_hook` itself, from
`state.env["ref_footnotes"]`). There's no supported extension point
between "footnote items get token-ized" and "footnote items get rendered"
to hook into without reimplementing part of mistune's own footnotes
plugin — real, but disproportionate scope for what's still a narrow edge
case (a block reference or heading specifically inside a footnote body),
so this is left as a second documented, deliberately-not-fixed-here gap
rather than patched, and pinned by
test_block_id_marker_inside_footnote_is_not_assigned_an_id /
test_heading_inside_footnote_is_not_assigned_an_id (test_render.py) for
the same reason the tight-list-item case is: this is a property of
mistune's plugin architecture, not something a code change on this side
alone can fix.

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
registers this plugin *after* its heading-id hook
(`_make_heading_id_hook`, this project's recursive replacement for
`mistune.toc.add_toc_hook`, which is registered nowhere — round 47
corrected three sentences here that named `add_toc_hook` as what
render.py registers), so headings claim a contested id first on a
collision (a `[[Page#Heading]]` wikilink should
reliably land on the actual heading, not on a paragraph whose block-id
happens to match its slug) — see render.py's `build_markdown` for exactly
where that ordering is pinned.
"""

import re
import unicodedata
from html import escape as escape_text

from mistune import HTMLRenderer
from mistune.core import BlockState
from mistune.markdown import Markdown

from wiki_api.markup import COMBINING_MARK_CHAR_CLASS_RANGES, extend_past_combining_marks, unique_id

# First-char class is `[^\W_]` ("a word character that isn't an
# underscore" -- i.e. any Unicode letter or digit), not `[A-Za-z0-9]` --
# the latter silently left a block-id marker whose first character is a
# non-ASCII letter (e.g. `^버그`) unrecognized as a marker at all, so it
# leaked as literal `^버그` text into the rendered paragraph instead of
# becoming an `id` attribute (found auditing this: headings and `#tags` in
# this same codebase already handle a Hangul-only leading character fine --
# see markup.py's `_TAG_RE` comment for the same fix, applied there first).
# `\w` under Python's default Unicode matching already covers Hangul/etc.
# as word characters; excluding just underscore from it (not digits, since
# a leading digit was always allowed here, unlike _TAG_RE) preserves every
# previously-accepted id unchanged.
#
# No longer `$`-anchored -- `\w` doesn't match a Unicode combining mark
# (category Mn/Mc/Me) at all, so a block-id ending in an NFD-decomposed
# accented character (e.g. `^café` with 'é' as base 'e' + a separate
# combining acute accent -- the same real, non-contrived scenario
# markup.py's `_TAG_RE`/render.py's `_TAG_PATTERN` were hardened against
# for tags in round 20, via the same `extend_past_combining_marks()` this
# module now also uses) used to make `[\w-]*$` unable to ever reach `$` at
# all -- not just truncate, the WHOLE match failed, leaving the literal
# `^café` text in the rendered paragraph with no `id` assigned (found
# auditing this in round 21). `_strip_block_id()` below now finds every
# `\^word` occurrence and keeps whichever one (if any) ends at the true
# end of the (rstripped) text -- preserving the original "only a marker
# whose run reaches the very end counts" semantics. It also runs each
# candidate's end through `extend_past_combining_marks()`, but since the
# round-26 change below that call can never advance (see that function's
# own docstring, corrected in round 47): the mark ranges are in the
# character class, so the class consumes them itself.
#
# `COMBINING_MARK_CHAR_CLASS_RANGES` (every Unicode Mn/Mc/Me codepoint) is
# baked directly into this character class as of round 26, not just a
# post-hoc `extend_past_combining_marks()` extension of the match's tail:
# for scripts whose combining marks appear MID-WORD, not only trailing
# (Hebrew nikud, Arabic tashkeel, Thai vowel/tone marks, Devanagari
# matras), a plain `\w`-based class stopped at the FIRST such mark, and
# the one-shot post-hoc extend below only ever advances past that one
# run -- it never resumes `\w`-matching afterward, so a marker like
# `^שָׁלוֹם` (Hebrew, marks interspersed between every base letter) never
# reached the true end of the paragraph text no matter how far the extend
# ran, and the WHOLE marker -- id and all -- silently failed to be
# recognized (found auditing this in round 26; see markup.py's own
# `_build_combining_mark_char_class_ranges()` docstring for the identical
# #tag-truncation half of this same bug).
#
# Public (no leading underscore) as of round 47, for the same reason
# markup.py's `WIKILINK_TEXT_*`/`mask_fenced_blocks` are: render.py's
# `_extract_block()` -- the half of `![[Note#^block-id]]` that has to find
# the very marker this module assigned an id to -- carried its own
# `[\w-]*` copy of this pattern and had never been given the mark ranges,
# so every id containing a combining mark got an id here, navigated fine
# from `[[Page#^id]]`, and reported "No such block" when transcluded.
# Shared as source text (rather than as the compiled object) because that
# side needs to anchor a `[ \t]*$` onto the same class.
BLOCK_ID_MARKER = r"(?:^|\s)\^([^\W_][\w" + COMBINING_MARK_CHAR_CLASS_RANGES + r"-]*)"
_BLOCK_ID_RE = re.compile(BLOCK_ID_MARKER)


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
    match = None
    for m in _BLOCK_ID_RE.finditer(stripped):
        end = extend_past_combining_marks(stripped, m.end())
        if end == len(stripped):
            match = (m, end)
    if match is None:
        return text, None
    m, end = match
    # NFC-normalized -- found auditing this in round 22: render.py's
    # `_heading_fragment()` (the OTHER half of a `[[Page#^block-id]]`
    # link's navigation) deliberately does NOT slugify a block-reference
    # fragment (unlike a heading fragment) -- it uses the link's own typed
    # `^block-id` text byte-for-byte, on the stated assumption that it
    # "must match it byte-for-byte rather than being independently
    # normalized". That assumption only holds if both sides happen to be
    # typed/composed identically -- if the paragraph's own `^block-id`
    # marker was written in one Unicode composition (e.g. NFD) and the
    # link referencing it was typed in a different one (e.g. NFC, the
    # more common keyboard-typed form), the two are visually identical
    # but not byte-for-byte equal, so the assigned `id` and the link's
    # `href` fragment silently diverge and the link stops navigating.
    # NFC-normalizing the id HERE, at assignment (the one place this
    # value is actually produced), is enough on its own: it makes this
    # side always agree with whatever `_heading_fragment()`'s own
    # matching round-22 fix below NFC-normalizes the link's typed text to.
    return text[: m.start()] + text[len(stripped) :], unicodedata.normalize("NFC", stripped[m.start(1) : end])


def _walk_paragraphs(tokens: list[dict], used_ids: set[str], id_counters: dict[str, int]) -> None:
    for tok in tokens:
        if tok["type"] == "paragraph" and "text" in tok:
            new_text, block_id = _strip_block_id(tok["text"])
            if block_id:
                tok["text"] = new_text
                tok.setdefault("attrs", {})["id"] = unique_id(block_id, used_ids, id_counters)
        if "children" in tok:
            _walk_paragraphs(tok["children"], used_ids, id_counters)


def blockref(used_ids: set[str], id_counters: dict[str, int]):
    """Plugin factory, not a plain plugin function — parameterized by
    `used_ids`, the *same* set render.py's heading-id generator writes into
    (see module docstring for why, and why registration order matters), and
    `id_counters`, the *same* "next suffix index to try" cache it also
    shares -- see `markup.unique_id`'s own docstring for why: without it,
    many paragraphs sharing one `^block-id` marker do O(n^2) work across a
    render instead of O(n) (found auditing this in round 17 -- e.g. a
    long document where every paragraph ends in the same `^note`-style
    marker, plausible ordinary content, not an adversarial input).
    """

    def plugin(md: Markdown) -> None:
        def hook(md: Markdown, state: BlockState) -> None:
            _walk_paragraphs(state.tokens, used_ids, id_counters)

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
        # `text.strip(" \t\n\r\f\v")` -- the explicit ASCII whitespace set,
        # not the bare `text.strip()` this originally shipped with --
        # because Python's default `str.strip()` treats every Unicode
        # category-Zs space (NBSP U+00A0, EM SPACE U+2003, IDEOGRAPHIC
        # SPACE U+3000, etc.) as whitespace too. A paragraph consisting of
        # exactly one of those isn't the comment-only case this check
        # exists for -- it's real, intentionally-typed content (a
        # full-width space in CJK text, e.g.) that CommonMark's own
        # blank-line rule doesn't treat as blank (that rule only covers
        # ASCII whitespace), so mistune legitimately hands it to this
        # renderer as a genuine paragraph -- but the original bare
        # `.strip()` silently dropped it anyway (found auditing this in
        # round 9, a regression in the fix below).
        if not text.strip(" \t\n\r\f\v"):
            # A paragraph whose only content was an Obsidian %%comment%%
            # (render.py's comment plugin strips it during inline parsing,
            # producing no token/no text -- possibly leaving a lone ASCII
            # space behind, e.g. "%%a%% %%b%%" -> " ", still correctly
            # caught here) shouldn't leave a stray empty <p></p> in the DOM
            # -- found auditing this: "# H\n\n%%c%%\n\nafter\n" rendered
            # "<h1...>H</h1>\n<p></p>\n<p>after</p>", a visible blank gap
            # between the heading and the following paragraph for a block
            # that produces zero real content. Only suppressed when there's
            # no `id` (the branch above already returns for that case) --
            # a block-id marker on an otherwise-comment-only paragraph
            # (e.g. "%%hidden%% ^anchor") still needs a home to anchor a
            # [[Page#^anchor]] link to, so that case keeps its (empty but
            # id'd) <p>.
            return ""
        return f"<p>{text}</p>\n"
