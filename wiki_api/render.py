"""Renders page markdown to HTML: GFM basics (Tier 1), Obsidian callouts
(Tier 2.5, callout.py), and Obsidian wikilinks/embeds/tags/comments
(Tier 2, this file) — see docs/SPEC.md §5.3 for the tier breakdown.

Wikilinks/embeds/tags are mistune *inline plugins*, not regex substitutions
over raw text — see markup.py's module docstring for why that distinction
is a correctness requirement (code fences), not a style choice.

A fresh `mistune.Markdown` instance is built on every call to
`render_page_html()`, closing the wikilink/embed renderers over that call's
`known_paths` snapshot (needed to resolve `[[Page Name]]` to a real page
path/URL, and to style links to not-yet-created pages differently). This is
simpler and more obviously correct than threading context through
mistune's shared parser state, at the cost of rebuilding a small set of
regexes per render — a non-issue at POC scale/traffic (docs/SPEC.md §6's
non-functional requirements don't call out markdown rendering latency as a
concern). If that stops being true, `build_markdown()` below is the one
place a per-process cache keyed on `known_paths` would go.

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
import unicodedata
from html import escape
from urllib.parse import quote

import mistune
from mistune.plugins.math import math_in_list, math_in_quote
from mistune.plugins.table import table_in_list, table_in_quote

from wiki_api.blockref import BlockRefHTMLRenderer, blockref
from wiki_api.callout import callout
from wiki_api.markup import (
    COMBINING_MARK_CHAR_CLASS_RANGES,
    build_target_index,
    extend_past_combining_marks,
    normalize_wikilink_target,
    resolve_target_path,
    unique_id,
)

# "math" renders $inline$/$$block$$ math wrapped in \(...\)/$$...$$ delimiters
# (already HTML-escaped by mistune itself — no new Python dependency), left
# for a client-side renderer to pick up; see templates.katex_head() and
# views.py's conditional injection of the KaTeX CDN tags.
#
# Known, deliberately-not-fixed-here limitation (found auditing this,
# round 7): if an inline math source literally contains the two-character
# sequence `\)` (e.g. `$\text{foo} \) bar$`), the rendered span becomes
# `\(\text{foo} \) bar\)` -- an extra closing delimiter sitting before the
# wrapper's own real one. This isn't a Python-side escaping bug (mistune's
# math plugin already HTML-escapes the span correctly for `<`/`>`/`&`);
# it's KaTeX's *client-side* auto-render extension (loaded via
# templates.KATEX_HEAD, not code this project owns) finding delimiters by
# literal substring-scanning the rendered text, with no awareness of which
# `\)` is the real wrapper boundary and which is just part of the math
# source. A real fix means either switching to server-side math
# pre-rendering (a much larger architectural change, replacing the whole
# client-side-KaTeX approach) or trying to escape backslashes in a way
# that can't also break ordinary LaTeX commands (which are themselves
# backslash-prefixed: `\text`, `\frac`, etc.) -- disproportionate scope for
# what's a narrow edge case (literal `\)` isn't standard notation inside
# `$...$`-delimited math to begin with). Pinned, not silently
# unacknowledged, by test_math_containing_literal_close_paren_escape_is_a_
# known_limitation in test_render.py.
_GFM_PLUGINS = ("table", "strikethrough", "task_lists", "footnotes", "mark", "math")

# Every character class below excludes `[`, not just `]`/`|`/`#` -- without
# it, this pattern is catastrophically backtracking (ReDoS), not just
# "technically imprecise" about what a target can contain. `[^\]|#]+`
# (the original shape) still allows `[`, so on input that's a long run of
# unterminated `[[`/`![[` with no closing `]]` anywhere -- e.g. `'[['*8000`
# -- the greedy target group at *each* of the n candidate start positions
# mistune's inline scanner tries first consumes the entire rest of the
# string (nothing stops it) and then backtracks one character at a time
# hunting for a `]]` that never appears: O(n) wasted work per start
# position * O(n) start positions = O(n^2) total. Measured directly
# against render_page_html before this fix: ~1.6s for an 8KB input, ~6s
# for 16KB, ~13.6s for 24KB -- clean quadratic scaling (found auditing
# this in round 13; a bare mistune.create_markdown() with no wiki plugins
# handles the identical input in 0.01s, confirming the quadratic blowup is
# from this pattern, not mistune itself). PageWriteRequest.content's cap
# is ~20,000,000 UTF-8 bytes (wiki_api/schemas.py), so this is trivially
# reachable by anyone who can save a page (this app has no real auth) --
# and worse than a one-page slowdown: storage.get_backlinks()/
# get_link_graph() re-scan every page's RAW content on every single
# request (this project's explicit "compute-on-the-fly, no persisted
# index" design -- see markup.py's identical _WIKILINK_RE, used by both),
# so one such page makes every other page's view and the site-wide graph
# views hang too, on every request, for as long as that page exists.
# Excluding `[` closes this off at the pattern-shape level: since a real
# Obsidian wikilink target/heading/display was never expected to contain
# an unescaped `[` to begin with (a `[` there would just start a nested
# `[[`, which isn't supported syntax), the greedy group can no longer
# cross into a second `[[` run at all -- a non-match now fails immediately
# at each start position instead of only after an O(n) backtrack, making
# the whole scan O(n) again.
# Heading/display groups use `*` (zero-or-more), not `+`, inside their
# character classes -- `[[Page|]]` (a trailing pipe with nothing after
# it) or `[[Page#]]` (a trailing hash with nothing after it) are real,
# plausible inputs (e.g. a user selects an alias's text after the `|` and
# hits delete without also removing the now-empty `|`, a common editing
# action), not contrived ones. With `+`, the group's own leading literal
# (`|`/`#`) still gets consumed trying to match, but with nothing left to
# close the `]]`, the WHOLE `\[\[...\]\]` alternative failed to match at
# that position at all -- mistune's inline parser fell through to plain,
# unrendered `[[Page|]]` text, and markup.py's sibling _WIKILINK_RE
# (extract_wikilinks(), used by get_backlinks()/get_link_graph()) failed
# identically, silently dropping the link from backlinks/graph data too
# (found auditing this in round 18). `*` lets the group match with zero
# captured characters instead -- downstream, `(m.group(...) or
# "").strip(...)` and the `if heading`/`if display` checks already treat
# an empty string the same as "not provided", so this correctly degrades
# to "no heading/no display", not a parse failure.
_WIKILINK_PATTERN = (
    # `(?<!(?<!\\)!)`, not the simpler `(?<!!)` this used to be -- the
    # outer lookbehind's only purpose (see this comment's own history) is
    # to keep this rule from re-matching a span the sibling `wikiembed`
    # rule below already claims, on the assumption that a literal `!`
    # immediately before `[[` in the raw source always means a live,
    # about-to-be-consumed embed marker. That assumption breaks when the
    # author writes `\![[Target]]` specifically to escape the `!` and get
    # a normal link, not an embed: mistune's own built-in `escape` inline
    # rule (registered ahead of every rule this module adds, and `!` is
    # one of CommonMark's escapable punctuation characters) consumes the
    # two-character `\!` sequence and moves the parser's cursor past both
    # characters, landing exactly on `[[` -- at which point `wikiembed`
    # can never match (its own pattern needs to start AT the `!`, already
    # consumed) AND the plain `(?<!!)` lookbehind here still re-reads the
    # raw *source string* at `pos-1` (still literally `!` -- the escape
    # rule only changes what gets rendered, not the underlying text a
    # lookbehind re-inspects) and incorrectly fires too, so NEITHER rule
    # matches and the whole `![[Target]]` span the author explicitly
    # tried to turn into a real link falls through as dead, unlinked
    # literal text instead (found auditing this in round 20). The fix:
    # only refuse to match when the preceding `!` is itself NOT preceded
    # by a backslash (i.e. only when it's a real, unescaped embed
    # marker) -- Python's `re` supports nesting fixed-width lookbehinds
    # of different widths, so this reads as "not preceded by an
    # (unescaped) `!`" rather than "not preceded by any `!`".
    r"(?<!(?<!\\)!)\[\[(?P<wl_target>[^\]|#\[]+)(?:#(?P<wl_heading>[^\]|\[]*))?(?:\|(?P<wl_display>[^\]\[]*))?\]\]"
)
_EMBED_PATTERN = r"!\[\[(?P<em_target>[^\]|#\[]+)(?:#(?P<em_heading>[^\]|\[]*))?(?:\|(?P<em_display>[^\]\[]*))?\]\]"
# Kept in sync with markup.py's _TAG_RE -- see that pattern's comment for
# why the first-char class is `[^\W\d_]` and not `[A-Za-z]` (non-ASCII
# tags like `#버그` rendered as plain text, silently, until this fix), and
# for why `COMBINING_MARK_CHAR_CLASS_RANGES` (every Unicode Mn/Mc/Me
# codepoint) is baked directly into the character class -- as of round
# 26, not just the narrow Latin \u0300-\u036f range this used to embed --
# a plain `\w`-based class alone silently truncates a tag at the first
# mid-word combining mark for scripts like Hebrew/Arabic/Thai/Devanagari,
# where marks are interspersed throughout a word rather than only
# trailing (found auditing this in round 26).
_TAG_PATTERN = r"(?<!\S)#(?P<tag_name>[^\W\d_][\w/" + COMBINING_MARK_CHAR_CLASS_RANGES + r"-]*)"
# `(?s:...)` (a *scoped* inline flag, not a bare `(?s)` prefix) turns on
# DOTALL just for this group's `.`, not for the whole combined pattern
# mistune builds by unioning every registered inline plugin's regex --
# found auditing this: the original `[^\n]*?` couldn't cross a newline at
# all, so Obsidian's multi-line `%%comment%%` form (explicitly supported --
# see docs/SPEC.md §5.3.2's "%%comment%% — 렌더링에서 제거", which doesn't
# say single-line-only) silently failed to match, leaking the literal `%%`
# markers and the "hidden" text straight into the rendered page instead of
# being removed. Still scoped to one paragraph/block, same as every other
# inline plugin here -- a comment spanning a blank line (i.e. crossing
# separate paragraphs) is a block-level concern this inline plugin was
# never going to handle either way.
_COMMENT_PATTERN = r"%%(?P<comment_text>(?s:.*?))%%"

#: Public (no leading underscore) because wiki_api/routers/assets.py imports
#: it too -- it's the one place both modules need to agree on "which
#: extensions does this app treat as an embeddable image", and having a
#: second, independently-maintained copy is exactly how they'd silently
#: drift apart (see assets.py's own comment on why it enforces this list,
#: not just this renderer).
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif")

_SLUG_STRIP_RE = re.compile(r"[*_`~\[\]()#]")
# `COMBINING_MARK_CHAR_CLASS_RANGES` baked directly into the ALLOWED
# (negated) set -- round 27, see slugify_heading()'s own docstring for the
# full reasoning: NFC normalization only folds a combining mark into its
# base letter when a PRECOMPOSED codepoint exists for that exact
# combination (true for many Latin accents, e.g. e + combining-acute ->
# e-acute) -- for scripts whose marks are never precomposable at all (Thai
# vowel/tone marks, Hebrew nikud, Arabic tashkeel, Devanagari vowel signs),
# NFC leaves them as separate combining codepoints no matter what, and the
# old `[^\w\s-]` class -- `\w` doesn't match a Unicode combining mark
# (category Mn/Mc/Me) -- silently DELETED them outright instead of just
# failing to fold them.
_SLUG_NONWORD_RE = re.compile(r"[^\w\s" + COMBINING_MARK_CHAR_CLASS_RANGES + r"-]")
_SLUG_WS_RE = re.compile(r"[\s_-]+")

# The two STATIC, structural `id` attributes every rendered page's own HTML
# document wraps `content_html` in -- `id="main-content"` (templates.py's
# `page_shell`, the `<main>` element wrapping literally every page this app
# serves) and `id="page-content"` (routers/views.py's `view_page`, the
# `<article>` wrapping this specific page's own rendered markdown). Found
# auditing this in round 41: `build_markdown()` below seeds `used_ids` (the
# set every heading id -- and every block reference id, see
# `_make_heading_id_fn`'s own docstring on why the two share one set --
# gets deduped against) as an EMPTY set on every render, with zero
# awareness that these two ids are already spoken for in the SURROUNDING
# document by the time `content_html` gets dropped into it. A page whose
# own markdown contains a heading that happens to slugify to exactly
# "main-content" or "page-content" (`# Main Content`, `## Page Content`,
# etc. -- entirely ordinary, unremarkable heading text, not adversarial
# input) got that literal `id` on its own `<h1>`/`<h2>` -- producing a
# document with the SAME `id` on two different elements (invalid HTML5 per
# spec, but not something browsers reject outright -- they just pick
# whichever one comes first). Since the structural wrapper always comes
# BEFORE the heading in document order, `getElementById("main-content")`/
# `getElementById("page-content")`/`#main-content`/`#page-content` fragment
# navigation -- the skip-link, and (for `page-content` specifically) any
# `[[Page#Main Content]]`-style wikilink pointing at that exact
# heading -- always resolves to the structural wrapper, never reaches the
# heading a reader (or a `[[...]]` link) actually meant. Reserved here so
# `unique_id()` (markup.py) transparently suffixes a colliding heading to
# "main-content_1"/"page-content_1" instead, the same mechanism that
# already resolves an ordinary heading-vs-heading or heading-vs-block-ref
# collision.
RESERVED_STRUCTURAL_IDS = frozenset({"main-content", "page-content"})


def slugify_heading(text: str) -> str:
    """Same slug algorithm used for both heading `id`s and `[[Page#Heading]]`
    link targets, so the two always agree. Heading text may still contain
    raw markdown emphasis markers at the point this runs (see
    mistune.toc.add_toc_hook's timing) — stripped out first on a best-effort
    basis rather than fully re-parsed, which is enough to produce a stable,
    readable slug even if it doesn't perfectly mirror inline parsing.

    NFC-normalized FIRST, before anything else -- found auditing this in
    round 22, the same combining-mark bug class already fixed elsewhere in
    this codebase (markup.py's `_TAG_RE`, blockref.py's `_BLOCK_ID_RE`,
    callout.py's `CALLOUT_MARKER`) but never applied here. `_SLUG_NONWORD_RE`
    used to strip anything outside `[\\w\\s-]`, and `\\w` doesn't match a
    Unicode combining mark (category Mn/Mc/Me) at all -- so an NFD-decomposed
    accented character (a base letter + a separate combining-accent
    codepoint, the same real, routine encoding this codebase's own prior
    audit rounds document for its actual Korean/accented content,
    depending on which IME/editor/OS produced it) had its accent silently
    DELETED outright rather than truncating a match early, while the exact
    same visible character typed in NFC form (a single precomposed
    codepoint, which IS `\\w`) survived unchanged. Since `slugify_heading()`
    is the single source of truth for BOTH sides of an anchor -- a
    heading's real `id` (via `_make_heading_id_fn`) AND a `[[Page#Heading]]`
    link's computed `#fragment` (via `_heading_fragment`, from whatever
    text the LINK itself was typed with) -- a heading and a link to it
    typed in different Unicode compositions used to silently compute two
    DIFFERENT slugs for the identical visible text, breaking navigation
    with no error anywhere. NFC-normalizing here, once, up front, means
    both sides agree regardless of which composition either was typed in.

    Round 22's NFC fix only covers marks NFC can actually fold into a
    precomposed base letter -- found auditing this in round 27, that's
    NOT every combining mark: NFC only folds a mark when a precomposed
    codepoint exists for that exact base-letter+mark combination, which is
    true for many Latin/Greek/Cyrillic accents but categorically false for
    Thai vowel/tone marks, Hebrew nikud, Arabic tashkeel, and Devanagari
    vowel signs -- those are ALWAYS separate, non-precomposable combining
    codepoints, NFC or not, and `_SLUG_NONWORD_RE` (before this fix) still
    silently deleted them. Two headings differing ONLY by such marks --
    genuinely different, meaningful words in that script -- could silently
    collapse to the identical slug: `unique_id()` disambiguates the
    SECOND one's `id` with a `_1` suffix, but a `[[Page#SecondHeading]]`
    link recomputes its fragment straight from `slugify_heading(heading)`
    with no way to know about that suffix, so it always lands on the
    FIRST heading instead -- silent, wrong navigation, no error anywhere.
    `_SLUG_NONWORD_RE` now bakes `COMBINING_MARK_CHAR_CLASS_RANGES` (every
    Unicode Mn/Mc/Me codepoint) directly into its allowed set instead,
    matching the approach every OTHER combining-mark fix in this codebase
    already uses (see this docstring's own round-22 paragraph above).
    """
    text = unicodedata.normalize("NFC", text)
    text = _SLUG_STRIP_RE.sub("", text)
    text = _SLUG_NONWORD_RE.sub("", text).strip().lower()
    return _SLUG_WS_RE.sub("-", text).strip("-")


def _make_heading_id_fn(used_ids: set[str], counters: dict[str, int]):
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

    `counters` is ALSO shared with `blockref.blockref()`, for the same
    reason `used_ids` is -- see `markup.unique_id`'s own docstring for why
    this turns an O(n^2) pathology (many headings/block-refs sharing one
    slug) into O(n) amortized, without weakening the cross-kind collision
    guarantee `used_ids` provides.
    """

    def heading_id(token: dict, index: int) -> str:
        slug = slugify_heading(token.get("text", "")) or f"section-{index + 1}"
        return unique_id(slug, used_ids, counters)

    return heading_id


def _make_heading_id_hook(heading_id):
    """Returns a `before_render_hook(md, state)` that assigns every heading
    token an `id` attribute -- the same job `mistune.toc.add_toc_hook`'s own
    `toc_hook` does, except recursively, not just over `state.tokens` (the
    *top-level* token list).

    mistune's `toc_hook` (mistune/toc.py) only ever iterates `state.tokens`
    directly -- it never looks inside a token's `children`, which is where
    a blockquote's/callout's/list-item's nested block content actually
    lives (confirmed directly: dumping `state.tokens` for `> ## Heading`
    at the point `before_render_hooks` run shows the heading already
    nested under the block_quote token's own `"children"` list -- block
    parsing has already happened by then, so the data this needs is
    there, mistune's own hook just never looks for it). A `## Heading`
    written inside a `>` blockquote, an Obsidian callout (this app's own
    Tier 2.5 feature -- callout.py, whose parsed tokens use the identical
    `children` shape), or a list item therefore got no `id` attribute at
    all: silently unreachable from a `[[Page#Heading]]` wikilink (its
    `href` still resolves to a fragment matching no element in the DOM)
    and silently dropped from the "On this page" TOC (routers/views.py's
    `_toc_html` requires the `id` attribute to even notice the heading
    exists) -- found auditing this in round 12. This directly contradicted
    this codebase's own test_heading_inside_footnote_is_not_assigned_an_id
    (test_render.py), whose comment claims a missing `id` is unique to
    footnote-nested headings; it wasn't.

    Replaces `add_toc_hook` outright (registered the same way, in the same
    `before_render_hooks` slot) rather than layering a second pass on top
    of it: this app never reads `add_toc_hook`'s own
    `state.env["toc_items"]`/`mistune.toc.render_toc_ul` output (the "On
    this page" nav is built a different way -- see `_toc_html` above --
    by regex-scanning the rendered HTML for `id="..."`), so nothing this
    project actually relies on is lost by not calling it.
    """

    def hook(md, state) -> None:
        def visit(tokens: list) -> None:
            for index, tok in enumerate(tokens):
                if tok.get("type") == "heading":
                    tok["attrs"]["id"] = heading_id(tok, index)
                children = tok.get("children")
                if children:
                    visit(children)

        visit(state.tokens)

    return hook


# -- wikilink / embed / tag / comment inline plugins -------------------------


#: `.strip(" \t\n\r\f\v")` -- the explicit ASCII whitespace set, not bare
#: `.strip()` -- for the identical reason blockref.py's
#: BlockRefHTMLRenderer.paragraph() (round 9) and callout.py's title
#: extraction (round 11) were both fixed the same way: Python's default
#: `str.strip()` treats every Unicode category-Zs space (NBSP U+00A0,
#: IDEOGRAPHIC SPACE U+3000, etc.) as blank too, not just ASCII whitespace.
#: A `display`/`heading` consisting of exactly one such character is real,
#: intentionally-typed content -- but the bare `.strip()` reduced it to an
#: empty string, which downstream is indistinguishable from "not provided
#: at all" (see render_wikilink/render_embed's `if heading`/`if display`
#: checks): for `display` that silently discards the author's chosen text
#: in favor of the raw target name; for `heading` it's worse than
#: cosmetic -- it drops the `#fragment` from the generated `href`
#: entirely, so the link silently stops navigating to the intended
#: heading/block at all (found auditing this in round 12, same bug class,
#: two files over from where it was already fixed twice).
_STRIP_CHARS = " \t\n\r\f\v"


def _parse_wikilink(inline, m, state) -> int:
    target = m.group("wl_target").strip(_STRIP_CHARS)
    if not target:
        # A whitespace-only target (e.g. `[[   ]]`) -- found auditing this
        # in round 30. `wl_target`'s own character class deliberately
        # uses `+` (one-or-more), not `*`, specifically so a genuinely
        # EMPTY `[[]]` never matches at all (see this pattern's own
        # comment on why heading/display, unlike target, safely use `*`)
        # -- but `+` alone doesn't distinguish "at least one real
        # character" from "at least one character that happens to be
        # nothing but spaces", and the latter still satisfies it. Left
        # unguarded, the stripped-to-empty target flowed straight through
        # into an invisible `<a></a>` (empty link text, since there's no
        # heading/display to fall back to either) pointing at the
        # nonsensical href `/wiki/.md` (`normalize_wikilink_target("")`
        # unconditionally appends `.md` since `"".endswith(".md")` is
        # False). Falls back to a plain "text" token carrying the
        # ORIGINAL raw matched text -- the same shape mistune's own core
        # inline rules use for "this looked like special syntax but isn't
        # really live" (see e.g. its own `escape`/`linebreak` rules) --
        # rendering `[[   ]]` back as ordinary, literal, HTML-escaped
        # text instead of a broken link.
        state.append_token({"type": "text", "raw": m.group(0)})
        return m.end()
    state.append_token(
        {
            "type": "wikilink",
            "attrs": {
                "target": target,
                "heading": (m.group("wl_heading") or "").strip(_STRIP_CHARS),
                "display": (m.group("wl_display") or "").strip(_STRIP_CHARS),
            },
        },
    )
    return m.end()


def _parse_embed(inline, m, state) -> int:
    target = m.group("em_target").strip(_STRIP_CHARS)
    if not target:
        # Same fix, same reasoning, as _parse_wikilink's identical guard
        # just above (round 30) -- `![[   ]]` used to produce an
        # embed-note `<span>` wrapping an equally invisible, equally
        # bogus-hrefed `<a></a>`.
        state.append_token({"type": "text", "raw": m.group(0)})
        return m.end()
    state.append_token(
        {
            "type": "wikiembed",
            "attrs": {
                "target": target,
                "heading": (m.group("em_heading") or "").strip(_STRIP_CHARS),
                "display": (m.group("em_display") or "").strip(_STRIP_CHARS),
            },
        },
    )
    return m.end()


def _parse_tag(inline, m, state) -> int:
    # Extended past any trailing combining marks, and NFC-normalized --
    # same fix and reasoning as markup.extract_tags()'s identical one (see
    # that function's docstring): `_TAG_PATTERN`'s `\w`-based character
    # class doesn't match a combining mark at all, so an NFD-decomposed
    # accented tag (e.g. `#café` written as base "e" + a separate
    # combining acute accent) used to have its match stop right after the
    # base letter -- silently rendering the truncated tag ("cafe") AND
    # leaking the now-orphaned combining-mark character as bare, unattached
    # text immediately after the rendered `</a>` (found auditing this in
    # round 20). `m.string` is the full source text mistune matched
    # against, so this reads past `m.end()` in that same text.
    end = extend_past_combining_marks(m.string, m.end())
    tag = unicodedata.normalize("NFC", m.group("tag_name") + m.string[m.end() : end])
    state.append_token({"type": "wikitag", "attrs": {"tag": tag}})
    return end


def _parse_comment(inline, m, state) -> int:
    # No token appended: the %%...%% span is consumed and simply produces
    # no output, which is all an Obsidian comment needs to do.
    return m.end()


def unresolved_page_href(target: str) -> str:
    """Builds the `/wiki/...` href for a wikilink/embed target that didn't
    resolve to an existing page -- i.e. what following it (or saving from
    the "create this page" prompt it leads to) would create the page at.

    Delegates the actual ".md"-suffix normalization to
    markup.normalize_wikilink_target() -- see that function's docstring
    for the full history here: this function used to carry its own,
    separate copy of that check (and at one point a wrong one, appending
    ".md" unconditionally instead of checking first -- see git history),
    which is exactly the "quietly reimplemented slightly wrong a second
    time" failure normalize_wikilink_target() now exists to prevent.
    Shared by both the wikilink and embed renderers below -- and, cross-
    module, by routers/views.py's graph-view accessible fallback link
    list -- for the same reason. The graph view's *client-side* JS
    hrefFor() carries yet another independent copy of this logic (can't
    share Python code with browser JS); keep that one in sync by hand if
    this one changes.

    `target` is NFC-normalized here before anything else -- found
    auditing this in round 22: `normalize_wikilink_target()` only ever
    fixes up the trailing ".md" and never touches Unicode composition
    (same as `get_link_graph()`'s own unresolved-target branch needed the
    identical fix for, in round 20 -- see that method's comment). Without
    it, two `[[PageName]]` references to a page that doesn't exist yet,
    typed in different (but visually identical) Unicode compositions --
    e.g. NFC-precomposed vs. NFD-decomposed Korean/accented text, the same
    real, non-contrived scenario this codebase's own docstrings repeatedly
    cite for its own Korean-team content -- rendered as two DIFFERENT
    hrefs pointing at two different not-yet-created pages: worse than a
    cosmetic mismatch, since saving "Create this page" from each one would
    silently fork what the author intended as a single page into two.
    """
    filename = normalize_wikilink_target(unicodedata.normalize("NFC", target))
    return f"/wiki/{quote(filename)}"


def _heading_fragment(heading: str) -> str:
    """Builds the `#fragment` suffix for a *resolved* wikilink/embed
    target's `heading` group (a heading name, or a `^block-id`), or `""` if
    none was given.

    Shared by both render_wikilink and render_embed below -- round 12's
    audit found render_embed had silently never done this at all despite
    taking the identical `heading` parameter (an `![[Page#Heading]]` embed
    always linked to the top of the target page, no matter what heading/
    block was named), a bug this codebase's own established pattern of
    hand-duplicating small pieces of logic across renderers (see
    unresolved_page_href's docstring on the graph view's client-side JS
    copy) makes exactly the kind of thing that's easy to reintroduce a
    second time by copy-pasting instead of sharing -- so this is a real
    function, not a comment asking two call sites to stay in sync by hand.

    Known, deliberately-not-fixed-here limitation (found auditing this in
    round 19), the same status as blockref.py's footnote/tight-list gaps:
    a heading whose text has no `\\w` characters at all (pure emoji or
    punctuation, e.g. `## 🎉🎉🎉`) slugifies to the empty string, so
    `_make_heading_id_hook`'s own heading-id assignment (render.py) falls
    back to a POSITIONAL id (`section-{index+1}`, the heading's index
    among its sibling tokens at render time) instead. This function has
    no way to reconstruct that fallback from `heading` alone -- a
    wikilink's typed heading text carries no positional information, only
    the literal characters the author typed -- so `[[Page#🎉🎉🎉]]`
    produces the empty fragment `"#"` (browsers just scroll to the top of
    the page) instead of matching the heading's real `id="section-N"`.
    Pinned by test_render.py's own
    test_wikilink_to_emoji_only_heading_does_not_match_its_real_id, not
    silently left unacknowledged; fixing this for real would mean
    changing what id a punctuation/emoji-only heading gets assigned in
    the first place (e.g. preserving the raw text instead of falling back
    to a position), a broader behavior change than this narrow function
    can make unilaterally.
    """
    if not heading:
        return ""
    if heading.startswith("^"):
        # Block reference ([[Page#^block-id]]), not a heading. Used
        # verbatim (no slugify) -- block IDs are already a restricted,
        # URL-safe charset (see blockref.py's _BLOCK_ID_RE) and, unlike
        # headings, are exactly what blockref.py assigns as the `id`
        # attribute on the referenced paragraph, so this must match it
        # byte-for-byte rather than being independently normalized.
        #
        # NFC-normalized (round 22), though -- "byte-for-byte" only
        # actually holds if both sides happen to be typed in the same
        # Unicode composition. blockref.py's `_strip_block_id()` got the
        # matching fix (NFC-normalizing the `id` it assigns, at
        # assignment) for the identical reason: a `^block-id` marker
        # written in one composition and a `[[Page#^block-id]]` link
        # typed in a different (but visually identical) one used to
        # silently mismatch and never navigate. NFC on THIS side too
        # (not just blockref.py's) is what actually closes the gap --
        # either side alone only fixes the cases where the OTHER side
        # already happened to be NFC.
        return f"#{quote(unicodedata.normalize('NFC', heading[1:]))}"
    return f"#{quote(slugify_heading(heading))}"


def _make_wikilink_renderer(path_index: dict[str, list[str]]):
    # `path_index` -- a PRE-BUILT `build_target_index()` result, not the
    # raw `known_paths` list this factory used to take and build its own
    # index from -- found auditing this in round 27: `_make_embed_renderer`
    # below independently built the exact same index from the exact same
    # `known_paths` list, so every `render_page_html()` call built it
    # TWICE (once per factory) instead of once. Not algorithmically severe
    # on its own (`build_markdown()` registers both factories on every
    # call, but `build_target_index()` is itself only O(known_paths), so
    # this was a 2x constant-factor redundancy, not a new O(P^2) blowup --
    # see that function's own docstring for the O(P^2)-per-*link* bug this
    # sharing was originally built to fix instead), but it's the same
    # class of avoidable, easily-shared redundant work this codebase has
    # otherwise been meticulous about eliminating. `build_markdown()` now
    # builds this ONCE and passes the same object to both factories.
    def render_wikilink(renderer, target: str, heading: str, display: str) -> str:
        label = escape(display) if display else escape(f"{target}#{heading}" if heading else target)
        resolved = resolve_target_path(target, path_index)
        if resolved is None:
            href = unresolved_page_href(target)
            return f'<a class="wikilink wikilink-new" href="{escape(href)}" title="Page not created yet">{label}</a>'
        href = f"/wiki/{quote(resolved)}{_heading_fragment(heading)}"
        return f'<a class="wikilink" href="{escape(href)}">{label}</a>'

    return render_wikilink


def _make_embed_renderer(path_index: dict[str, list[str]]):
    # `path_index` -- a PRE-BUILT `build_target_index()` result, shared
    # with `_make_wikilink_renderer` -- see that factory's identical
    # comment (round 27) for why this is no longer built here separately.
    def render_embed(renderer, target: str, heading: str, display: str) -> str:
        if target.lower().endswith(IMAGE_EXTENSIONS):
            alt = escape(display or target)
            # NFC-normalized before building `src` -- found auditing this
            # in round 22, the same fix (and same reasoning)
            # unresolved_page_href() just above needed for not-yet-created
            # WIKI pages: there's no known-asset index to *resolve*
            # `target` against here (assets.py's own module docstring: no
            # upload endpoint exists for this POC, images are placed
            # directly under WIKI_ROOT out-of-band), so this can't
            # guarantee the result byte-for-byte matches whatever
            # composition the real on-disk file happens to be saved in on
            # a composition-sensitive filesystem (ordinary Linux/ext4, as
            # opposed to this dev sandbox's macOS/APFS, which folds
            # Unicode-canonically-equivalent lookups transparently and
            # would otherwise mask this) -- that remains the same
            # deliberately-deferred case-insensitive/composition-aliasing
            # question GPC-191 already covers elsewhere. What this DOES
            # fix: two `![[café.png]]` embeds of "the same" image, typed
            # in different (but visually identical) Unicode compositions
            # across different pages, now consistently produce the SAME
            # `src` instead of two different ones -- at least one of which
            # was always going to 404 anyway, but silently pointing at two
            # different URLs for what authors intend as one image is its
            # own, independently worth-fixing consistency bug.
            src = escape(f"/assets/{quote(unicodedata.normalize('NFC', target))}")
            return f'<img class="wiki-embed-image" src="{src}" alt="{alt}">'
        # Note transclusion is deliberately NOT recursively rendered here
        # (see docs/SPEC.md §5.1's "Tier 2" note on embeds) -- doing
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
        resolved = resolve_target_path(target, path_index)
        # label: same "explicit display, else target#heading, else bare
        # target" fallback as render_wikilink above -- an embed's label
        # used to just drop the heading silently (`display or target`),
        # giving no visual indication a heading/block was even parsed.
        label = escape(display) if display else escape(f"{target}#{heading}" if heading else target)
        if resolved is None:
            href = unresolved_page_href(target)
        else:
            href = f"/wiki/{quote(resolved)}{_heading_fragment(heading)}"
        return f'<span class="wiki-embed-note">↳ embeds <a href="{escape(href)}">{label}</a></span>'

    return render_embed


def render_tag(renderer, tag: str) -> str:
    href = escape(f"/tags/{quote(tag)}")
    return f'<a class="wikitag" href="{href}">#{escape(tag)}</a>'


# Trigger characters for each of this module's own inline rules -- the
# first character each pattern actually *consumes* once its leading
# zero-width lookbehind assertion (if any) is skipped over. Used by
# _patch_inline_fast_trigger_chars() below.
_WIKI_RULE_START_CHARS = {
    "wikilink": {"["},
    "wikiembed": {"!"},
    "wikitag": {"#"},
    "wikicomment": {"%"},
}


def _patch_inline_fast_trigger_chars() -> None:
    """Restores mistune's inline-parser fast-path optimization for
    documents that include this module's own wikilink/embed/tag/comment
    rules -- without this, EVERY page render in this app (not just
    adversarial input) pays a several-times constant-factor performance
    tax, on every single view, since this project computes markdown on
    the fly with no render cache.

    mistune's `InlineParser.parse()` (mistune/inline_parser.py) calls
    `_get_fast_trigger_chars()` on every iteration of its main parse loop
    to skip ahead through plain runs of text with a cheap single-char
    scan, instead of re-testing every registered rule's full regex at
    every position. That function derives each rule's "first character it
    can start matching on" via the module-level `_get_rule_start_chars(name,
    pattern)`, which returns a HARDCODED set for a fixed list of rule
    names it knows about (`known = {"escape": {"\\\\"}, "link": {"!", "["},
    "footnote": {"["}, ...}`) and only falls back to guessing from
    `pattern[0]` for any name it doesn't recognize -- and that guess bails
    (returns `None`) whenever the first character is a regex metacharacter
    (`_REGEX_META_CHARS`, which includes `(`).

    Our own rule names -- "wikilink"/"wikiembed"/"wikitag"/"wikicomment" --
    aren't in mistune's `known` dict, so they fall through to the guess.
    `_WIKILINK_PATTERN`/`_TAG_PATTERN` (both above) start with a leading
    lookbehind assertion (`(?<!!)`/`(?<!\\S)`, added to correctly exclude
    `![[...]]`/a `#` preceded by a non-space character) -- so `pattern[0]`
    for both is `(`, and the guess returns `None` for them.

    The moment ANY registered rule returns `None`, `_get_fast_trigger_chars`
    doesn't just skip that one rule -- it sets its result to `None` for the
    WHOLE inline parser (mistune's own loop: `if rule_chars is None:
    self._fast_trigger_chars = None; return None`), permanently disabling
    the fast-path for every other rule too (escape, codespan, emphasis,
    links, autolinks, footnotes, math, table, ...). Worse, mistune's own
    memoization is broken for exactly this outcome: its cache check is
    `if chars is not None: return chars`, which can't distinguish "not
    computed yet" from "computed, and the real answer is None" -- so once
    the real answer genuinely IS `None` (our case), the function re-walks
    every registered rule and re-invokes the guess from scratch on EVERY
    call, i.e. once per inline-parse-loop iteration, not once per render
    (found auditing this in round 15: cProfile on a 6000-line input showed
    `_get_fast_trigger_chars` called 6,000 times for that one render, and
    the existing ReDoS-regression tests below -- which measure real wall-
    clock time -- intermittently failed their 3s ceiling at 5-10s as a
    direct, measured consequence, on ordinary non-adversarial-shaped
    input, not just the pathological cases those tests construct).

    There's no supported way to register additional names into mistune's
    hardcoded `known` dict (`register()` takes no trigger-char parameter),
    so this monkeypatches the module-level `_get_rule_start_chars` to
    recognize our own rule names too, falling through to the original
    function for every other name -- every built-in and third-party
    plugin rule's own behavior is completely untouched. Same "no supported
    extension point" situation, and the same idempotently-guarded patching
    approach, as `callout.py`'s `_patch_list_break_rules` (see that
    function's own docstring for the identical reasoning applied to a
    different private mistune function).

    Correcting an earlier version of this docstring (found auditing this in
    round 37, alongside the identical fix to `_patch_list_break_rules`'s own
    docstring): despite what this used to say, the patch is NOT applied
    once at module import -- this function is called from
    `build_markdown()` below, which itself runs on every page render (this
    project builds a fresh `Markdown` instance per render, no cache -- see
    this module's own docstring). What's actually once-only is the
    underlying MUTATION: the `_wiki_patched` guard below makes
    `_get_rule_start_chars` get monkeypatched on the first call across the
    process's lifetime and become an immediate no-op on every call after
    that. This check-then-act has no lock around it, unlike essentially
    every other piece of shared mutable state this project touches --
    deliberately: CPython's GIL makes the guarded attribute assignment
    itself atomic, so two racing request threads produce, at worst, one
    redundant but behaviorally-identical patch object, never a torn or
    inconsistent state (see `_patch_list_break_rules`'s docstring for the
    full version of this reasoning).
    """
    import mistune.inline_parser as _inline_parser_module

    original = _inline_parser_module._get_rule_start_chars
    if getattr(original, "_wiki_patched", False):
        return  # already patched -- the common case on every render after the first

    def _patched(name: str, pattern: str | None) -> set[str] | None:
        if name in _WIKI_RULE_START_CHARS:
            return _WIKI_RULE_START_CHARS[name]
        return original(name, pattern)

    _patched._wiki_patched = True  # type: ignore[attr-defined]
    _inline_parser_module._get_rule_start_chars = _patched


def build_markdown(known_paths: list[str]) -> mistune.Markdown:
    """Builds a `mistune.Markdown` for one render call. See the module
    docstring for why this is built fresh per call rather than cached."""
    _patch_inline_fast_trigger_chars()

    # Built ONCE here and shared by both plugins below, rather than each
    # independently calling `build_target_index(known_paths)` itself --
    # found auditing this in round 27: `_make_wikilink_renderer` and
    # `_make_embed_renderer` both register on EVERY `build_markdown()`
    # call (i.e. every `render_page_html()` call), so building the index
    # separately in each meant every render did the O(known_paths) index
    # build TWICE for the identical `known_paths` list -- see
    # `_make_wikilink_renderer`'s own comment for the full reasoning.
    path_index = build_target_index(known_paths)

    def wikilink_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikilink", _WIKILINK_PATTERN, _parse_wikilink, before="link")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register("wikilink", _make_wikilink_renderer(path_index))

    def embed_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikiembed", _EMBED_PATTERN, _parse_embed, before="link")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register("wikiembed", _make_embed_renderer(path_index))

    def tag_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikitag", _TAG_PATTERN, _parse_tag, before="link")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register("wikitag", render_tag)

    def comment_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikicomment", _COMMENT_PATTERN, _parse_comment, before="link")

    # Shared between the heading-id generator and blockref's plugin (see
    # both docstrings, and markup.unique_id) so headings and block
    # references dedupe `id` attributes against each other, not just within
    # their own kind. `id_counters` is the "next suffix index to try" cache
    # markup.unique_id's own docstring explains -- also shared between the
    # two, for the same reason `used_ids` is.
    #
    # Pre-seeded with `RESERVED_STRUCTURAL_IDS`, not started empty -- found
    # auditing this in round 41, see that constant's own docstring for the
    # full finding: without this, a heading/block-ref slugifying to
    # exactly "main-content"/"page-content" silently collided with the
    # SURROUNDING document's own structural wrapper ids (templates.py's
    # `page_shell`/routers/views.py's `view_page`), which this function has
    # no visibility into otherwise (it only ever sees `content_html`'s own
    # body, never the page shell it later gets embedded in).
    used_ids: set[str] = set(RESERVED_STRUCTURAL_IDS)
    id_counters: dict[str, int] = {}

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
            # Bare "table" (in _GFM_PLUGINS) only handles a table as a
            # top-level block -- it needs these two extra plugins,
            # registered the same way math_in_quote/math_in_list are just
            # above, for mistune to also recognize one inside a blockquote
            # or list item. Without them a table nested in either context
            # (or inside a callout, since callout.py's block_quote_rules
            # insertion means callouts share this exact code path -- see
            # its own docstring citing table_in_quote/table_in_list as the
            # pattern it mirrors) silently rendered as literal `| a | b |`
            # text instead of an actual <table> (found auditing this).
            table_in_quote,
            table_in_list,
            callout,
            wikilink_plugin,
            embed_plugin,
            tag_plugin,
            comment_plugin,
        ],
    )
    # Order matters here, not just for readability: before_render_hooks run
    # in registration order (mistune.Markdown.parse), and that order — not
    # document order — decides who wins a contested id. The heading-id hook
    # is registered first on purpose, so blockref's hook (registered after)
    # only ever claims a bare slug that headings didn't already take — see
    # _make_heading_id_fn's docstring.
    #
    # `_make_heading_id_hook` (this module), not `mistune.toc.add_toc_hook`
    # directly: see that function's own docstring for why -- in short,
    # add_toc_hook only assigns ids to *top-level* headings, silently
    # skipping any heading nested inside a blockquote/callout/list item.
    md.before_render_hooks.append(_make_heading_id_hook(_make_heading_id_fn(used_ids, id_counters)))
    blockref(used_ids, id_counters)(md)
    return md


def render_page_html(body: str, known_paths: list[str]) -> str:
    """Renders a page's markdown *body* (frontmatter already split off via
    `markup.split_frontmatter`) to HTML. `known_paths` should be every page
    path in the wiki (e.g. `LocalFileStorage.list_page_paths()`), used to
    resolve wikilink targets."""
    md = build_markdown(known_paths)
    return md(body)
