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

A GFM table keeps its shape when a body row has too many or too few cells
(`_patch_table_rows()`), so an unescaped `[[Target|Display]]` in a cell no
longer costs the table. Escaping that pipe is still the exact spelling: when a
row happens to come out the right width anyway, GFM's split stands and the link
is cut in two.

**GFM's own escape now works, and this paragraph said the opposite until
2026-08-28.** What it said was that a backslash before the pipe "avoids the
cell-split but isn't wired up on the wikilink side either (it ends up inside
the resolved target instead of being stripped), so there's no clean
workaround today beyond avoiding `|Display` text inside table cells" — true
when written, and the reason `mcp_server.INSTRUCTIONS` deployed a
work-around to every agent. `markup.link_parts()` is where it is wired up:
the wikilink rule was the ONE inline construct in this pipeline that ignored
a backslash escape mistune's own `escape` rule honours everywhere else
(measured: `a \\| b` renders `<p>a | b</p>`, and `| x \\| y |` is one cell
reading `x | y`), because a wikilink match claims its whole span raw before
that rule can act. `[[Page.md\\|shown]]`, `[[Page.md#H\\|shown]]`,
`[[Page.md#^blk\\|shown]]` and `![[logo.png\\|label]]` now each keep the table
AND address what they say. It needed no table-cell hook — see
`link_parts()`'s docstring for why the unescape is correct outside a table
too, and for the residual it therefore carries.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from functools import partial
from html import escape
from itertools import groupby
from typing import cast
from urllib.parse import quote, unquote

import mistune
from mistune.plugins.math import math_in_list, math_in_quote
from mistune.plugins.table import table_in_list, table_in_quote

from moziwiki.blockref import BLOCK_ID_MARKER, BlockRefHTMLRenderer, blockref
from moziwiki.callout import callout
from moziwiki.markup import (
    AUDIO_EXTENSIONS as _MARKUP_AUDIO_EXTENSIONS,
)
from moziwiki.markup import (
    COMBINING_MARK_CHAR_CLASS_RANGES,
    EMBED_BLOCK_PATTERN,
    INLINE_HTML_PATTERN,
    MACRO_BLOCK_PATTERN,
    MACRO_PATTERN,
    WIKILINK_TEXT_DISPLAY,
    WIKILINK_TEXT_HEADING,
    AliasIndex,
    asset_candidates,
    atx_heading_line,
    block_span_at,
    blockquote_depth,
    build_target_index,
    extend_past_combining_marks,
    link_parts,
    markdown_link_stays_relative,
    markdown_link_target,
    mask_fenced_blocks,
    normalize_wikilink_target,
    page_url,
    resolve_asset_path,
    resolve_link_parts,
    resolve_target_path,
    split_frontmatter,
    unique_id,
)
from moziwiki.markup import (
    EMBEDDABLE_EXTENSIONS as _MARKUP_EMBEDDABLE_EXTENSIONS,
)
from moziwiki.markup import (
    IMAGE_EXTENSIONS as _MARKUP_IMAGE_EXTENSIONS,
)
from moziwiki.markup import (
    OFFICE_EXTENSIONS as _MARKUP_OFFICE_EXTENSIONS,
)
from moziwiki.markup import (
    PDF_EXTENSIONS as _MARKUP_PDF_EXTENSIONS,
)
from moziwiki.markup import (
    VIDEO_EXTENSIONS as _MARKUP_VIDEO_EXTENSIONS,
)
from moziwiki.plugins import Wiki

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
# templates/katex_head.html, not code this project owns) finding delimiters by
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
# is ~20,000,000 UTF-8 bytes (moziwiki/schemas.py), so this is trivially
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
    # `wl_target` is `*` (zero-or-more), not the `+` it used to be, so
    # Obsidian's SAME-NOTE link forms -- `[[#Heading]]` and `[[#^block-id]]`
    # -- match at all. Those have no target by design: they address a section
    # of the page they are written on. An empty target is only meaningful
    # WITH a heading, so `_parse_wikilink` still rejects a target-less,
    # heading-less `[[]]`/`[[|display]]` back to literal text; the guard
    # moved there rather than staying in this character class.
    # The heading/display groups admit a single `[`/`]` through the
    # TEMPERED classes imported from markup.py (round 45) -- see
    # `WIKILINK_TEXT_HEADING`'s own comment there for the full finding.
    # In short: round 13's blanket `[` exclusion was only ever load-bearing
    # on `wl_target`, and applying it to the other two groups meant a
    # heading containing bracketed prose (real content in this wiki, see
    # that comment) matched NEITHER this pattern nor markup.py's -- so the
    # reader was shown raw `[[...]]` source text where a link belonged.
    # `wl_target` deliberately keeps the strict class; that is the one the
    # ReDoS regression test exercises.
    r"(?<!(?<!\\)!)\[\[(?P<wl_target>[^\]|#\[]*)"
    r"(?:#(?P<wl_heading>" + WIKILINK_TEXT_HEADING + r"*))?"
    r"(?:\|(?P<wl_display>" + WIKILINK_TEXT_DISPLAY + r"*))?\]\]"
)
# Same `*`-not-`+` change, same reason: `![[#Heading]]` is Obsidian's
# same-note section embed. Same tempered heading/display classes, too.
_EMBED_PATTERN = (
    r"!\[\[(?P<em_target>[^\]|#\[]*)"
    r"(?:#(?P<em_heading>" + WIKILINK_TEXT_HEADING + r"*))?"
    r"(?:\|(?P<em_display>" + WIKILINK_TEXT_DISPLAY + r"*))?\]\]"
)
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

#: Re-exported from markup.py, which now owns it -- see there. It moved
#: down a layer because the EXTRACTORS need it too (an embed's target
#: being an image is what makes it not a page link), and markup.py is the
#: layer they live in and the one this module already imports from.
#: Re-exported rather than just imported for use, since assets.py has
#: always reached it through this module.
IMAGE_EXTENSIONS = _MARKUP_IMAGE_EXTENSIONS
PDF_EXTENSIONS = _MARKUP_PDF_EXTENSIONS
VIDEO_EXTENSIONS = _MARKUP_VIDEO_EXTENSIONS
AUDIO_EXTENSIONS = _MARKUP_AUDIO_EXTENSIONS
OFFICE_EXTENSIONS = _MARKUP_OFFICE_EXTENSIONS
EMBEDDABLE_EXTENSIONS = _MARKUP_EMBEDDABLE_EXTENSIONS

#: A wikilink as it appears inside a HEADING, reduced to the text a reader
#: actually sees. `[[Page#Heading|Display]]` shows "Display"; without a
#: display pipe, `[[Page#Heading]]` shows "Page#Heading" and `[[#Heading]]`
#: shows "Heading". Applied before `_SLUG_STRIP_RE` below, which would
#: otherwise merely delete the brackets and leave BOTH halves in the slug.
#:
#: Built from `markup.WIKILINK_TEXT_*`, not from hand-rolled classes --
#: found auditing this in round 47. This pattern is a FOURTH wikilink
#: regex, added after round 13 killed the unterminated-`[[` ReDoS by
#: excluding `[` from the classes in `markup.py`, and it never received
#: that exclusion: `[^\]|]*?` and `[^\]]*?` both admit `[`, so on a run of
#: `[[` the target group can cross into the next `[[` at every one of n
#: start positions. Measured: `.sub()` alone went 3000 -> 0.75s, 6000 ->
#: 3.60s, 12000 -> 14.78s, clean quadratic, while `_SLUG_STRIP_RE` on the
#: identical input took 0.0018s -- this one regex, not the slug pipeline.
#: It runs on the raw text of EVERY heading (`_make_heading_id_fn`) and on
#: every heading-looking line of a transcluded body (`_extract_section`),
#: so a 24KB page whose body is `# ` + `[[`*12000 made `GET /wiki/<page>`
#: take ~10s and `GET /orphan-assets` -- which renders every page in the
#: vault -- pay it again on every request for as long as the file existed.
#: The two existing ReDoS regression tests put the pathological string in
#: a PARAGRAPH, which never reaches `slugify_heading()`, so they passed.
#:
#: The fix is NOT round 13's blanket `[` exclusion: round 45 deliberately
#: replaced that on the heading/display groups with these tempered
#: alternations, because a heading carrying bracketed prose is real
#: content in this wiki. Their branches are mutually exclusive, so there
#: is nothing to backtrack through, and `\[(?!\[)` still refuses to run
#: past the next `[[`, which is what bounds each start position. Sharing
#: the classes also stops this pattern drifting from `markup._WIKILINK_RE`
#: about which links exist, which is the whole reason they are public.
_SLUG_WIKILINK_RE = re.compile(
    r"!?\[\[(?P<target>" + WIKILINK_TEXT_HEADING + r"*?)"
    r"(?:\|(?P<display>" + WIKILINK_TEXT_DISPLAY + r"*?))?\]\]"
)

#: Code, which is kept, or a comment, which is not: whichever opens first has the other inside it.
_SLUG_COMMENT_RE = re.compile(r"(`+[^`]*`+)|<!--(?:(?!<!--|-->)[\s\S])*-->")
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
# document wraps `content_html` in -- `id="main-content"` (templates/
# base.html, the `<main>` element wrapping literally every page this app
# serves) and `id="page-content"` (templates/view_page.html, the
# `<article>` wrapping this specific page's own rendered markdown -- the
# template `routers/views.py`'s `view_page` renders, not that function:
# views pass data and never build a tag in Python, see AGENTS.md). Found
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
#
# "backlinks-panel" joined them in round 56, for the identical reason one
# step removed: the page view's backlinks rail is a `<details>` carrying that
# `id`, and `?backlinks=1#backlinks-panel` is the link the no-JS path follows
# to it. A page whose own body contains `## Backlinks` slugifies to
# "backlinks" -- which does NOT collide -- but `### Backlinks panel` does
# slugify to exactly "backlinks-panel", and, the wrapper coming first in
# document order, the heading then loses its anchor to a rail panel the
# reader was not linking to. Reproduced directly with the unreserved
# `id="backlinks"` spelling, which is why the panel is not called that.
RESERVED_STRUCTURAL_IDS = frozenset({"main-content", "page-content", "backlinks-panel"})


def _without_comments(html: str) -> str:
    """`html` less its `<!-- comments -->`. One that is not closed stays, for its author to see."""
    # Not a regex: with many openers and no closer, each would search to the end.
    kept, at = [], 0
    while (start := html.find("<!--", at)) >= 0 and (end := html.find("-->", start + 4)) >= 0:
        kept.append(html[at:start])
        at = end + 3
    return "".join(kept) + html[at:]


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
    # Wikilinks reduced to their VISIBLE text first -- found by writing
    # documentation in this wiki and finding every anchor dead. A heading
    # written in this wiki's own established style,
    # `### [[#D1. Title|D1]]. Title`, reaches here as raw markdown (see the
    # `add_toc_hook` timing note above), and `_SLUG_STRIP_RE` only removes
    # the brackets and pipe -- leaving BOTH the link target and its display
    # text in the slug, so the id came out as `d1-titled1-title` while a
    # `[[Page#D1. Title]]` link pointing at it slugified to `d1-title`. The
    # id and the link disagreed, silently, on every such heading in the
    # wiki (~110 pages of imported content used exactly this pattern).
    #
    # Fixing it HERE rather than in the content is what makes those pages
    # work untouched: this one function is deliberately shared by both
    # sides (heading ids and `[[Page#Heading]]` targets, see the docstring
    # above), and a link's own heading text never contains wikilink syntax,
    # so the reduction is a no-op on that side and cannot desynchronize
    # them.
    text = _SLUG_COMMENT_RE.sub(lambda m: m.group(1) or "", text)
    text = _SLUG_WIKILINK_RE.sub(lambda m: m.group("display") or m.group("target"), text)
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
    `toc_items` requires the `id` attribute to even notice the heading
    exists) -- found auditing this in round 12. This directly contradicted
    this codebase's own test_heading_inside_footnote_is_not_assigned_an_id
    (test_render.py), whose comment claims a missing `id` is unique to
    footnote-nested headings; it wasn't.

    Replaces `add_toc_hook` outright (registered the same way, in the same
    `before_render_hooks` slot) rather than layering a second pass on top
    of it: this app never reads `add_toc_hook`'s own
    `state.env["toc_items"]`/`mistune.toc.render_toc_ul` output (the "On
    this page" nav is built a different way -- see `toc_items` below --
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
#:
#: This constant now strips `display` only. `target` and `heading` moved to
#: `markup.link_parts()` on 2026-08-28, which strips with `markup`'s own
#: copy of this same set for this same reason -- the two are kept in sync by
#: the comment on that copy, exactly as they were when this file did the
#: stripping itself. Nothing above changed; the paragraph is kept whole
#: because it is the argument for both halves and `display` still lives
#: here.
_STRIP_CHARS = " \t\n\r\f\v"


def _parse_wikilink(inline, m, state) -> int:
    # `markup.link_parts()`, not two `.strip()` calls on the raw groups: it
    # is the one body that removes GFM's table-pipe escape, and it is shared
    # with `markup.extract_wikilinks()` so this renderer and that extractor
    # cannot disagree about what `[[Page.md\|shown]]` addresses. See its
    # docstring for the rule and for why it is not scoped to table cells.
    target, heading = link_parts(m, "wl_")
    if not target and heading:
        # Obsidian's same-note link: `[[#Heading]]` / `[[#^block-id]]`.
        # Deliberately kept as an ordinary "wikilink" token with an empty
        # target rather than a new token type -- the renderer's only extra
        # job is to skip page resolution and emit a bare `#fragment`, and a
        # second token type would have to be threaded through every
        # renderer/plugin that already handles this one.
        #
        # Note the asymmetry with markup.py's `_WIKILINK_RE`, which keeps
        # `+` on its own target group ON PURPOSE: that regex feeds
        # `extract_wikilinks()`, i.e. `PageRead.links`, `get_backlinks()`
        # and `get_link_graph()`. A same-note anchor is not a relationship
        # between two pages, so it must NOT become a graph edge or a
        # backlink -- otherwise every page that cites its own sections
        # would link to itself and pollute its own backlink list. Leaving
        # that pattern alone is what keeps this feature free of that whole
        # class of noise; don't "fix" the two regexes into agreement.
        state.append_token(
            {
                "type": "wikilink",
                "attrs": {
                    "target": "",
                    "heading": heading,
                    "display": (m.group("wl_display") or "").strip(_STRIP_CHARS),
                },
            },
        )
        return m.end()
    if not target:
        # A whitespace-only target (e.g. `[[   ]]`) -- found auditing this
        # in round 30. `wl_target` was `+` (one-or-more) back then, so a
        # genuinely EMPTY `[[]]` could not match at all and only the
        # whitespace-only shape reached here -- but `+` alone didn't
        # distinguish "at least one real character" from "at least one
        # character that happens to be nothing but spaces", and the latter
        # still satisfied it. (The group is `*` today, for the same-note
        # `[[#Heading]]` form -- see this pattern's own comment -- which is
        # why the last paragraph below now also applies.) Left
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
        #
        # Since the target group became `*`, this branch also catches a
        # genuinely empty `[[]]` / `[[|display]]` -- both reach here only
        # when there is no heading either (the same-note branch above
        # already returned otherwise), which is exactly the case with
        # nothing to link to.
        state.append_token({"type": "text", "raw": m.group(0)})
        return m.end()
    state.append_token(
        {
            "type": "wikilink",
            "attrs": {
                "target": target,
                "heading": heading,
                "display": (m.group("wl_display") or "").strip(_STRIP_CHARS),
            },
        },
    )
    return m.end()


def _parse_embed(inline, m, state) -> int:
    target, heading = link_parts(m, "em_")
    if not target and not heading:
        # Same fix, same reasoning, as _parse_wikilink's identical guard
        # just above (round 30) -- `![[   ]]` used to produce an
        # embed-note `<span>` wrapping an equally invisible, equally
        # bogus-hrefed `<a></a>`. Now also covers a bare `![[]]`, which the
        # `*` target group made matchable.
        #
        # A target-less embed WITH a heading is a real form though --
        # `![[#Heading]]`, Obsidian's same-note section embed -- so it falls
        # through to the token below, same as `_parse_wikilink` above.
        state.append_token({"type": "text", "raw": m.group(0)})
        return m.end()
    state.append_token(
        {
            "type": "wikiembed",
            "attrs": {
                "target": target,
                "heading": heading,
                "display": (m.group("em_display") or "").strip(_STRIP_CHARS),
            },
        },
    )
    return m.end()


def _parse_embed_block(block, m, state) -> int | None:
    """Block-level `![[...]]` on a line of its own -- Obsidian's block embed.

    Returns the offset PAST the line's own newline, not `m.end()`. The
    pattern ends at `$`, which under `re.M` stops just BEFORE the `\\n`, and
    round 51 measured what leaving that one character behind costs: mistune's
    block loop finds its next rule match at the following line, so the
    newline in between becomes `add_paragraph("\\n")` -- an OPEN paragraph
    that this line's block has no business opening. Two things then go wrong
    at once. A following setext underline converts it, so
    `"![[Note]]\\n---\\nafter\\n"` rendered an EMPTY `<h2 id="section-2"></h2>`
    (and `"===\\n"` an empty `<h1>`), a heading nobody wrote that also claims
    a slug in the TOC and in `[[Page#Heading]]` resolution. And a CommonMark
    type-7 raw HTML block -- the one kind that may NOT interrupt a paragraph
    -- was refused by `parse_raw_html`'s `state.append_paragraph()`, so
    `"![[Note]]\\n<span>\\nSee [[Alpha]] and #realtag\\n"` kept the wikilink and
    the tag LIVE inside a paragraph while `markup._mask_chunk()`, which
    correctly reads `<span>` as the head of a type-7 block, blanked them out
    of `/graph`, backlinks, `/check-links`, `/tags/*` and
    `retarget_wikilinks()`. Consuming the newline is what makes the two agree:
    the embed is one whole line, exactly like the ATX heading it is modelled
    on, and the next line starts a block.
    """
    target, heading = link_parts(m, "eb_")
    if not target and not heading:
        # Nothing addressable. Falls through to the inline path (which has
        # its own literal-text guard) rather than being claimed here, so
        # `![[]]` on its own line still renders as the literal text it is.
        return None
    state.append_token(
        {
            "type": "wikiembed_block",
            "attrs": {
                "target": target,
                "heading": heading,
                "display": (m.group("eb_display") or "").strip(_STRIP_CHARS),
            },
        },
    )
    end = m.end()
    return end + 1 if state.src[end : end + 1] == "\n" else end


def _embed_notice(message: str, label: str) -> str:
    return f'<div class="wiki-embed wiki-embed-missing"><p>{escape(message)}: {escape(label)}</p></div>'


def _asset_notice(message: str, escaped_label: str) -> str:
    """The attachment flavour of `_embed_notice`, and deliberately a `<span>`.

    Kept adjacent to its sibling so a change to how this wiki says "that
    embed is broken" sees both, because they differ in two ways that make
    one function serving both wrong:

    - **Shape.** A note embed is block-level and its caller emits it as-is.
      An attachment embed renders in BOTH contexts from one helper
      (`_asset_embed_element`), and the block caller wraps whatever it gets
      in `<p>` -- so a `<div>` here would be a `<div>` inside a `<p>`, which
      the parser closes early. `<span>` is valid in both, and
      `.wiki-embed-missing` is colour and font-style only, so it needs no
      block box to look right.
    - **Escaping.** `_embed_notice` takes a RAW label and escapes it;
      `_asset_embed_element`'s contract is that its label arrives already
      escaped. Passing one to the other would double-escape, so the
      difference is in the signature rather than left to be remembered.
    """
    return f'<span class="wiki-embed-missing">{escape(message)}: {escaped_label}</span>'


def _unresolved_asset_message(target: str, asset_index: dict[str, list[str]]) -> str:
    """Why an embed target that FAILED to resolve did so.

    Called only once the caller has an authoritative index AND resolution
    against it came back empty, so this decides between the two ways that
    happens rather than re-deciding whether it happened.

    They get different sentences because they need different fixes, and one
    of them is not about a missing file at all. `asset_candidates()` is what
    tells them apart -- the same split its docstring describes for orphan
    detection, asked here by a third caller with a third question. An
    ambiguous target is a file that EXISTS, more than once; calling that "no
    such attachment" would send someone looking for a file that is sitting
    right there.
    """
    _key, candidates = asset_candidates(target, asset_index)
    if len(candidates) > 1:
        return "Ambiguous attachment name"
    return "No such attachment"


def _embed_source_body(
    target: str,
    heading: str,
    label: str,
    path_index: dict[str, list[str]],
    ctx: _EmbedContext,
    alias_index: AliasIndex = None,
) -> tuple[str, str, str | None]:
    """Finds the markdown a block embed should transclude.

    Returns `(source_body, cycle_key, early_html)`. A non-None `early_html` is
    a finished replacement for the whole embed -- the target does not exist,
    cannot be read, or there is no storage wired in to read it with -- and the
    caller returns it as-is.

    Split out of `render_embed_block` to keep both under the complexity limit
    this project lints for, not as a speculative abstraction: the "where does
    the content come from" question genuinely is separate from "how deep are
    we and what do we slice out of it".
    """
    if ctx.expansions is not None:
        # Bounded on request. A same-document `![[#Heading]]` never reaches the
        # `source` callable at all, so a caller that budgets by BYTES READ -- as
        # the orphan scan does -- bounds nothing against a page that embeds its
        # own sections k times: expansion is quadratic in k and the source is
        # never consulted. Counting expansions catches both shapes with one
        # number. Left at None for ordinary rendering, which is unchanged.
        if ctx.expansions[0] <= 0:
            # RAISED, not rendered as a notice. A notice is right for a reader
            # -- the page still shows -- and a lie to any caller that reads the
            # output to learn what the page references: the render "succeeds"
            # while silently missing every embed past this point. Only a caller
            # that set a cap can reach this, and the page view sets none.
            raise EmbedExpansionsExhausted
        ctx.expansions[0] -= 1
    if not target:
        # `![[#Heading]]` -- a section of the document being rendered.
        return ctx.body, f"#{heading}", None
    resolved = resolve_target_path(target, path_index, alias_index)
    if resolved is None:
        href = escape(unresolved_page_href(target))
        return (
            "",
            "",
            f'<div class="wiki-embed wiki-embed-missing"><p>'
            f'<a class="wikilink wikilink-new" href="{href}" title="Page not created yet">'
            f"{escape(label)}</a></p></div>\n",
        )
    if ctx.source is None:
        # No storage access wired in (any caller rendering a page in
        # isolation -- most tests, any future non-web caller). The old
        # link-only behaviour is the honest fallback here: it says where the
        # content lives instead of pretending there is none.
        href = escape(f"{page_url(resolved)}{_heading_fragment(heading)}")
        return "", "", f'<div class="wiki-embed wiki-embed-note">↳ embeds <a href="{href}">{escape(label)}</a></div>\n'
    raw = ctx.source(resolved)
    if raw is None:
        return "", "", _embed_notice("Embedded page could not be read", label) + "\n"
    _meta, source_body = split_frontmatter(raw)
    return source_body, f"{resolved}#{heading}", None


def _asset_src(target: str, resolved: str | None) -> str:
    """The `src` for an `![[image.png]]` embed, given what resolution already answered.

    Takes the ALREADY-resolved path rather than the index, because its one
    caller now needs that answer for a second purpose (whether to render a
    notice at all) and resolving twice for one embed is the duplicated-work
    shape this file keeps having to remove. `None` means resolution was not
    attempted (no index) or did not succeed -- both keep the literal path,
    and the two are told apart by the caller, not here.

    ONE helper for both embed renderers -- the inline one and the block one
    -- because two copies of "how an attachment becomes a URL" is how the
    same embed starts rendering differently depending on whether it happened
    to sit on its own line.

    Resolution also quietly fixes something the old literal path could only
    mitigate. Round 22 NFC-normalized `target` here and said plainly why it
    was not a real fix: with no asset index to resolve against, a name typed
    in one Unicode composition could not be matched to a file saved in
    another, so the best available behaviour was to make every spelling
    produce the SAME (possibly 404ing) URL. There is an index now, so a
    resolved path is used EXACTLY as it came off the filesystem -- correct
    on a composition-sensitive filesystem rather than merely consistent.
    Normalizing it here would re-introduce the very mismatch resolution just
    removed.

    An unresolved target keeps the old behaviour rather than becoming an
    error: making a broken attachment VISIBLE belongs to `check_links` and
    the graph, not to a silent change in what the renderer emits. The
    exceptions are the kinds that show nothing (recordings) or show something
    indistinguishable from working (Office attachments) --
    `_INVISIBLY_BROKEN_EXTENSIONS`, see `_asset_embed_element`.
    """
    if resolved is not None:
        return escape(f"/assets/{quote(resolved)}")
    return escape(f"/assets/{quote(unicodedata.normalize('NFC', target))}")


#: The exact opening tag an `![[report.xlsx]]` embed renders, and the
#: substring `routers/views.py` tests `content_html` against to decide whether
#: a page needs the preview dialog and its script. Shared as a constant for
#: the same reason `MERMAID_BLOCK_MARKER` is -- see its comment, including why
#: a page cannot forge this string to force the script onto other readers
#: (`escape=True`, so raw HTML typed into a page arrives as `&lt;a ...`).
#:
#: Emitted WITHOUT a trailing `>` so the marker is the whole discriminator: a
#: gate testing for `<a class="wiki-embed-office"` must not also match a
#: hypothetical `wiki-embed-office-something` class added later.
OFFICE_ATTACHMENT_MARKER = '<a class="wiki-embed-office"'

#: The embed kinds whose failure a READER cannot see. Video and audio render
#: an empty player (see `_asset_embed_element`); an Office attachment renders
#: an anchor that looks exactly like a working one until it is clicked, which
#: is the same silence one step later. Images (`alt`) and PDFs (the `<object>`
#: fallback link) do show something, so they keep the literal path.
_INVISIBLY_BROKEN_EXTENSIONS = VIDEO_EXTENSIONS + AUDIO_EXTENSIONS + OFFICE_EXTENSIONS


def _asset_embed_element(target: str, label: str, asset_index: dict[str, list[str]] | None) -> str | None:
    """The HTML for an `![[file.ext]]` attachment embed, or None if not one.

    Both embed renderers dispatch through this, for the reason `_asset_src()`
    is shared: two copies of "which element does a .mp4 get" is how the same
    embed renders as a video on its own line and as something else mid-
    sentence.

    `label` is already HTML-escaped by the caller.

    The five kinds do NOT degrade equally when the file is missing, and it is
    worth being exact rather than reassuring about which do:

    - `<img>` shows its `alt` text. Visible.
    - `<object>` falls back to its child `<a>`. Visible, and the reason it is
      `<object>` and not `<embed>`: `<embed>` is a void element and cannot
      carry fallback at all, so a PDF the browser declines to show inline
      would leave nothing on the page.
    - `<video>`/`<audio>` show NOTHING. Their child content is fallback for a
      user agent that does not support the ELEMENT -- every current browser
      does -- and is explicitly not shown for a source that fails to load
      (HTML Standard: "User agents should not show this content to the
      user"). Confirmed in Chromium: a missing `.mp4` renders an empty
      300x150 player, `innerText` empty, `error` MEDIA_ELEMENT_ERROR.
    - An Office attachment (2026-08-26) renders an `<a>`, which is visible --
      and that is exactly the problem, because it is visible in a way that is
      INDISTINGUISHABLE from a working one. An `<img>` with no file shows a
      broken-image glyph; a link to a file that is not there looks correct
      until a reader clicks it and gets a 404. It joins the silent kinds.

    The label is still passed as that child, because it costs nothing and is
    correct for the case it actually covers.

    **The silent cases are closed here (SPEC section 4.10, step 4's open gap,
    2026-08-25; extended to Office attachments 2026-08-26):**
    when the asset index is authoritative and says the target resolves to
    nothing, those kinds render a visible notice INSTEAD of an element that
    would show nothing (or, for Office, nothing wrong). This does reverse a
    piece of step 2 -- "an unresolved target keeps today's literal path" --
    and the reversal is deliberately narrow:

    - Only the kinds a reader cannot see fail (`_INVISIBLY_BROKEN_EXTENSIONS`).
      Images and PDFs already degrade where a reader can see it, so marking
      them would be cosmetic rather than closing a silence, and it would churn
      the common case (images) for no gain. The wiki's own stylesheet already
      states the policy this restores: a missing embed "states what happened
      in place, rather than rendering nothing -- a silently empty gap is
      indistinguishable from content that simply isn't there".
    - Only when `asset_index is not None`. A backend that cannot enumerate
      attachments has not established that anything is missing, and step 2
      keeps those two states apart precisely so this kind of check cannot
      confuse them.

    `_asset_src()`'s literal-path behaviour is untouched and still applies to
    images and PDFs, so the step 2 rule stands everywhere it was actually
    load-bearing.
    """
    lowered = target.lower()
    if not lowered.endswith(EMBEDDABLE_EXTENSIONS):
        return None
    # Resolved ONCE, here, and handed to everything below. Two questions are
    # asked of the same answer -- "does this render a notice" and "what is the
    # src" -- and asking the index twice for one embed is the duplicated-work
    # shape this file keeps having to remove.
    resolved = resolve_asset_path(target, asset_index) if asset_index is not None else None
    # A recording that resolves to nothing renders a player with no content and
    # no error a reader can see -- and an Office link that resolves to nothing
    # looks exactly like one that does -- so both say so instead. Images and
    # PDFs fall through; they already show something. `asset_index is not None`
    # is the load-bearing half: without an index nothing has been established.
    if resolved is None and asset_index is not None and lowered.endswith(_INVISIBLY_BROKEN_EXTENSIONS):
        return _asset_notice(_unresolved_asset_message(target, asset_index), label)
    src = _asset_src(target, resolved)
    if lowered.endswith(OFFICE_EXTENSIONS):
        # An ordinary link, and everything that makes it a preview is
        # additive: `office_preview.js` binds its click handler to this exact
        # class, and the file it needs is already the href. With the script
        # gated off, blocked, or still loading, the click is a plain
        # navigation to `/assets/...`, which answers `Content-Disposition:
        # attachment` -- so the DOWNLOAD works with no JavaScript at all and
        # the preview is the enhancement on top. That ordering is the
        # requirement rather than an accident: a reader must never be left
        # with a file they can see named and cannot obtain.
        return f'{OFFICE_ATTACHMENT_MARKER} href="{src}">{label}</a>'
    if lowered.endswith(IMAGE_EXTENSIONS):
        return f'<img class="wiki-embed-image" src="{src}" alt="{label}">'
    # `preload="metadata"`, not the browser default of "auto": a page can
    # carry several recordings, and fetching each of them in full on load
    # would make an ordinary article cost tens of megabytes to open. The
    # metadata is only what the controls need to draw a duration.
    if lowered.endswith(VIDEO_EXTENSIONS):
        return f'<video class="wiki-embed-video" src="{src}" controls preload="metadata">{label}</video>'
    if lowered.endswith(AUDIO_EXTENSIONS):
        return f'<audio class="wiki-embed-audio" src="{src}" controls preload="metadata">{label}</audio>'
    return f'<object class="wiki-embed-pdf" data="{src}" type="application/pdf"><a href="{src}">{label}</a></object>'


def _make_embed_block_renderer(
    path_index: dict[str, list[str]],
    known_paths: list[str],
    ctx: _EmbedContext,
    used_ids: set[str],
    id_counters: dict[str, int],
    alias_index: AliasIndex = None,
    asset_index: dict[str, list[str]] | None = None,
    asset_paths: list[str] | None = None,
):
    def render_embed_block(renderer, target: str, heading: str, display: str) -> str:
        label = display or (f"{target}#{heading}" if heading else target or f"#{heading}")

        # An attachment on its own line is still just that attachment --
        # there is nothing to transclude, and this keeps `![[diagram.png]]`
        # behaving exactly as it did before block embeds existed.
        element = _asset_embed_element(target, escape(display or target), asset_index)
        if element is not None:
            return f"<p>{element}</p>\n"

        source_body, key, early = _embed_source_body(target, heading, label, path_index, ctx, alias_index)
        if early is not None:
            return early

        if key in ctx.stack:
            return _embed_notice("Circular embed skipped", label) + "\n"
        if len(ctx.stack) >= MAX_EMBED_DEPTH:
            return _embed_notice(f"Embed nested deeper than {MAX_EMBED_DEPTH} levels", label) + "\n"

        if heading.startswith("^"):
            fragment = _extract_block(source_body, heading[1:])
            missing = "No such block"
        elif heading:
            fragment = _extract_section(source_body, heading)
            missing = "No such section"
        else:
            fragment, missing = source_body, "Embedded page is empty"
        if not fragment:
            return _embed_notice(missing, label) + "\n"

        inner = render_page_html(
            fragment,
            known_paths,
            embed=_EmbedContext(
                source=ctx.source,
                stack=(*ctx.stack, key),
                body=source_body,
                expansions=ctx.expansions,
                wiki=ctx.wiki,
            ),
            used_ids=used_ids,
            id_counters=id_counters,
            alias_index=alias_index,
            asset_paths=asset_paths,
            # Carried down, or a caller that handed indexes in to avoid
            # rebuilding them per page pays for a rebuild per EMBED instead --
            # the same complexity bug the parameter exists to remove, one level
            # deeper.
            prebuilt_indexes=(path_index, asset_index),
        )
        return f'<div class="wiki-embed">{inner}</div>\n'

    return render_embed_block


def _macro_call(m: re.Match[str]) -> dict[str, str]:
    return {"macro": m.group("macro_name"), "args": m.group("macro_args")}


def _parse_macro(inline, m, state) -> int:
    state.append_token({"type": "wikimacro", "raw": m.group(0), "attrs": _macro_call(m)})
    return m.end()


def _parse_macro_block(block, m, state) -> int:
    state.append_token({"type": "wikimacro_block", "raw": m.group(0).strip(), "attrs": _macro_call(m)})
    return m.end() + 1


def _macro_plugin(wiki: Wiki | None, render_plain: Callable[[str], str]):
    """The mistune plugin that answers macro calls with `wiki`'s plugins."""

    def render_macro(renderer, raw: str, macro: str, args: str) -> str:
        if wiki and wiki.find(macro, "macro"):
            return wiki.run(macro, "macro", args, render_plain, inline=True)
        return escape(raw)

    def render_macro_block(renderer, raw: str, macro: str, args: str) -> str:
        if wiki and wiki.find(macro, "macro"):
            return wiki.run(macro, "macro", args, render_plain)
        return f"<p>{escape(raw)}</p>\n"

    def plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikimacro", MACRO_PATTERN, _parse_macro, before="link")
        # `before="table"` for the reason `embed_block_plugin` gives.
        md.block.register("wikimacro_block", MACRO_BLOCK_PATTERN, _parse_macro_block, before="table")
        if md.renderer:
            md.renderer.register("wikimacro", render_macro)
            md.renderer.register("wikimacro_block", render_macro_block)

    return plugin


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
    return page_url(filename)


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


def _make_wikilink_renderer(path_index: dict[str, list[str]], alias_index: AliasIndex = None):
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
        if not target:
            label = escape(display or f"#{heading}")
            # Same-note anchor (`[[#Heading]]` / `[[#^block-id]]`, see
            # _parse_wikilink). No page to resolve and no page prefix on the
            # href: it points at an id inside the document being rendered, so
            # it can never be "not created yet" and never needs the
            # unresolved-link treatment. `_heading_fragment` already knows
            # both forms -- slugified heading text, or a verbatim NFC block
            # id -- which is why this needs no fragment logic of its own.
            return f'<a class="wikilink" href="{escape(_heading_fragment(heading))}">{label}</a>'
        resolved, heading, label = resolve_link_parts(target, heading, display, path_index, alias_index)
        label = escape(label)
        if resolved is None:
            href = unresolved_page_href(target)
            return f'<a class="wikilink wikilink-new" href="{escape(href)}" title="Page not created yet">{label}</a>'
        href = f"{page_url(resolved)}{_heading_fragment(heading)}"
        return f'<a class="wikilink" href="{escape(href)}">{label}</a>'

    return render_wikilink


def _make_embed_renderer(
    path_index: dict[str, list[str]],
    alias_index: AliasIndex = None,
    asset_index: dict[str, list[str]] | None = None,
):
    # `path_index` -- a PRE-BUILT `build_target_index()` result, shared
    # with `_make_wikilink_renderer` -- see that factory's identical
    # comment (round 27) for why this is no longer built here separately.
    def render_embed(renderer, target: str, heading: str, display: str) -> str:
        # Element choice, resolution, and NFC handling all live in
        # `_asset_embed_element()`/`_asset_src()` -- shared with the block
        # renderer so an embed cannot mean two different things depending on
        # whether it sat on its own line.
        element = _asset_embed_element(target, escape(display or target), asset_index)
        if element is not None:
            return element
        # Note transclusion is deliberately NOT recursively rendered here.
        # The reason is the NEXT paragraph's alone -- this renderer is
        # registered on the inline parser, so inline-safe markup is all it
        # can emit, while a transcluded note is block content. It renders a
        # clearly labeled link instead; follow it to read the embedded note.
        # docs/SPEC.md §5.3.2's Tier 2 note gave a second reason ("needs
        # cycle detection across the whole embed graph"); that one is spent,
        # and saying so here matters because it is the reason someone would
        # cite to keep the inline form a link -- §5.3.5 superseded it, and
        # `_EmbedContext.stack` below is the guard it asked for. Only the
        # BLOCK rule transcludes; both inline forms stay labeled links.
        #
        # Inline-safe markup only (<span>, not <div>): this plugin is
        # registered on the *inline* parser, so it can render anywhere
        # inline content can appear -- inside a paragraph, a table cell, a
        # list item, etc. A block-level element here would end up nested
        # inside whatever <p> (or similar) wraps it, which is invalid HTML
        # and makes browsers close the wrapper early in unexpected places.
        # label: same "explicit display, else target#heading, else bare
        # target" fallback as render_wikilink above -- an embed's label
        # used to just drop the heading silently (`display or target`),
        # giving no visual indication a heading/block was even parsed.
        label = escape(display) if display else escape(f"{target}#{heading}" if heading else target)
        if not target:
            # `![[#Heading]]` -- a same-note section embed. Still not
            # recursively rendered, for the same reason the cross-note form
            # isn't (see the note above): this stays a labeled link. The
            # cycle-detection argument is admittedly weaker here (a section
            # of the current page cannot recurse through other pages), but
            # rendering it inline would mean duplicating a chunk of the page
            # into itself, which is its own kind of confusing -- and keeping
            # one behaviour for both forms is what stops readers having to
            # learn two rules.
            return (
                f'<span class="wiki-embed-note">↳ embeds '
                f'<a href="{escape(_heading_fragment(heading))}">{label}</a></span>'
            )
        resolved = resolve_target_path(target, path_index, alias_index)
        if resolved is None:
            # The same anchor `render_wikilink` emits for the same
            # condition, and round 50 found this branch resolving the
            # target, branching on it, and then DISCARDING the answer:
            # both arms differed only in the href, so `- ![[Real.md]]` and
            # `- ![[Missing.md]]` rendered as two visually identical
            # italic "↳ embeds" links. Nothing red, no `+` cue, no tooltip
            # -- and no empty gap to notice either, which is the whole
            # reason wiki.css's own "a missing embed states what happened
            # in place" rule exists. The block path already said so
            # (`wiki-embed-missing`), and so did the missing-ATTACHMENT
            # path one branch up; this is the inline note path, which is
            # what runs for an embed in a list item, a table cell, a
            # heading, a callout body or mid-sentence.
            href = unresolved_page_href(target)
            return (
                f'<span class="wiki-embed-note">↳ embeds '
                f'<a class="wikilink wikilink-new" href="{escape(href)}" '
                f'title="Page not created yet">{label}</a></span>'
            )
        href = f"{page_url(resolved)}{_heading_fragment(heading)}"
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


#: A whole `[[...]]`, whose display pipe is not a cell boundary.
_LINK_SPAN_RE = re.compile(r"\[\[[^\[\]]*\]\]")


def _patch_table_rows() -> None:
    """Keeps a table whose body rows differ in width, as GFM does.

    mistune gives up on the WHOLE table when one row has a cell too many or too
    few. Here a short row is padded. Surplus cells are folded into the last one
    rather than dropped as GFM does, so a stray `|` in the prose loses no text
    and no link that the graph already counted. In such a row the pipe of a
    `[[Page|text]]` is not taken for a cell boundary.

    Patched the same way, and for the same reason, as
    `_patch_inline_fast_trigger_chars()`: there is no hook for it.
    """
    import mistune.plugins.table as _table_module

    original = _table_module._process_row
    if getattr(original, "_wiki_patched", False):
        return

    def _patched(text: str, aligns: list[str | None]) -> dict | None:
        row = original(text, aligns)
        if row is not None:
            return row
        outside = _LINK_SPAN_RE.sub(lambda m: " " * len(m[0]), text)
        pipes = [i for i, c in enumerate(outside) if c == "|" and not _table_module._is_escaped_pipe(outside, i)]
        starts = [0, *(i + 1 for i in pipes)][: len(aligns)]
        ends = [*pipes[: len(starts) - 1], len(text)]
        cells = [text[start:end].strip() for start, end in zip(starts, ends, strict=True)]
        cells += [""] * (len(aligns) - len(cells))
        children = [
            {"type": "table_cell", "text": cell, "attrs": {"align": align, "head": False}}
            for cell, align in zip(cells, aligns, strict=True)
        ]
        return {"type": "table_row", "children": children}

    _patched._wiki_patched = True  # type: ignore[attr-defined]
    _table_module._process_row = _patched


#: The exact opening tag `WikiHTMLRenderer.block_code` emits for a mermaid
#: fence, and the substring `routers/views.py` tests `content_html` against to
#: decide whether that page needs the (3.5 MB) vendored mermaid bundle.
#: Shared as a constant rather than repeated as a literal at the call site --
#: the KaTeX gate right next to it hardcodes its own `'class="math"'` string,
#: which is exactly the kind of pair that silently stops agreeing when one
#: side's markup changes.
#:
#: A page cannot forge this string to force the bundle onto other readers:
#: `build_markdown` constructs the renderer with `escape=True`, so raw HTML
#: typed into a page is escaped (`&lt;pre ...`), and the same text inside a
#: code fence has its quotes escaped to `&quot;` as well. The only way this
#: tag reaches `content_html` is this renderer emitting it.
MERMAID_BLOCK_MARKER = '<pre class="mermaid">'


class WikiHTMLRenderer(BlockRefHTMLRenderer):
    """Adds mermaid fenced-block support on top of blockref's paragraph ids.

    A subclass override rather than a `renderer.register()` plugin for the
    same reason `BlockRefHTMLRenderer.paragraph` is one -- see that class's
    docstring: `block_code` is a name `HTMLRenderer` already defines, and
    `BaseRenderer._get_method` always prefers the built-in method over a
    registered callable for a name it already has, so registering would
    silently do nothing.

    `link`/`image` are overridden for the same reason, to read a destination
    the way GitHub Wiki does: `[text](Page-Name)` opens that page and
    `![alt](images/x.png)` shows that attachment. `block_html`/`inline_html`
    leave out comments, as GitHub does; other HTML shows as it was typed.
    """

    #: Set by `build_markdown()`.
    path_index: dict[str, list[str]] | None = None
    alias_index: AliasIndex = None
    asset_index: dict[str, list[str]] | None = None
    wiki: Wiki | None = None
    render_plain: Callable[[str], str] | None = None

    def render_token(self, token: dict, state) -> str:
        # The block rule for macros is a top-level one. Alone in a paragraph of
        # a quote or a list item, a macro may show a list just as well.
        children = token.get("children") or []
        if self.wiki and token["type"] in ("paragraph", "block_text"):
            # What a reader sees, line by line: of a comment, only the blanks around it.
            shown = (
                c
                for c in children
                if c["type"] not in ("text", "inline_html") or _without_comments(c["raw"]).strip(" \t\n\r\f\v")
            )
            by_line = groupby(shown, key=lambda c: c["type"] in ("softbreak", "linebreak"))
            lines = [list(line) for is_break, line in by_line if not is_break]
            if lines and all(len(line) == 1 and line[0]["type"] == "wikimacro" for line in lines):
                html = "".join(
                    super(WikiHTMLRenderer, self).render_token({**c, "type": "wikimacro_block"}, state) for [c] in lines
                )
                block_id = token.get("attrs", {}).get("id")
                return f'<div id="{escape(block_id)}">\n{html}</div>\n' if block_id else html
        return super().render_token(token, state)

    def block_html(self, html: str) -> str:
        shown = _without_comments(html)
        return super().block_html(shown) if shown.strip() else ""

    def inline_html(self, html: str) -> str:
        return super().inline_html(_without_comments(html))

    def _asset_url(self, url: str) -> str:
        """`url`, or the `/assets/` URL of the attachment it names in the vault."""
        if not self.asset_index or not url.lower().endswith(EMBEDDABLE_EXTENSIONS) or url.startswith(("/", "../")):
            return url
        resolved = resolve_asset_path(unquote(url).removeprefix("./"), self.asset_index)
        return f"/assets/{quote(resolved)}" if resolved else url

    def image(self, text: str, url: str, title: str | None = None) -> str:
        return super().image(text, self._asset_url(url), title)

    def link(self, text: str, url: str, title: str | None = None) -> str:
        page = markdown_link_target(url)
        if self.path_index is None or page is None or markdown_link_stays_relative(page[0], self.path_index):
            return super().link(text, self._asset_url(url), title)
        target, heading = page
        resolved = resolve_target_path(target, self.path_index, self.alias_index)
        if resolved is None:
            css, href, title = "wikilink wikilink-new", unresolved_page_href(target), "Page not created yet"
        else:
            css, href = "wikilink", f"{page_url(resolved)}{_heading_fragment(heading)}"
        return super().link(text, href, title).replace("<a ", f'<a class="{css}" ', 1)

    def block_code(self, code: str, info: str | None = None) -> str:
        """Renders ```mermaid fences into the container mermaid.js expects.

        `<pre class="mermaid">` holding the *escaped diagram source* is
        mermaid's own documented input shape, and it degrades correctly on
        its own: with JavaScript off, the bundle blocked, or the diagram
        malformed (`mermaid.run` is called with `suppressErrors`), the reader
        still sees the diagram's source text instead of a blank gap -- the
        same "the no-JS state is still useful" reasoning behind the graph
        view's keyboard-accessible fallback list.

        Escaping is required, not incidental: a label containing `<` or `&`
        would otherwise break out of the element. It costs nothing at render
        time because mermaid reads `textContent`, which decodes the entities
        back to the original characters.

        The info string is matched on its first word, lowercased, so
        ```mermaid, ```Mermaid and ```mermaid title=x all count -- matching
        how the base implementation derives its own `language-` class.
        """
        name = info.strip().split(None, 1)[0] if info and info.strip() else ""
        if self.wiki and self.render_plain and self.wiki.find(name, "processor"):
            return self.wiki.run(name, "processor", code, self.render_plain)
        if name.lower() == "mermaid":
            return f"{MERMAID_BLOCK_MARKER}{escape(code)}</pre>\n"
        return super().block_code(code, info)


# -- note transclusion (Obsidian `![[Note]]` embeds) --------------------------
#
# Supersedes this project's earlier "embeds render as a labeled link, never
# recursively" decision (docs/SPEC.md §5.3.2's Tier 2 note): the reason given
# there was that doing it correctly needs cycle detection across the embed
# graph, which is exactly what `_EmbedContext.stack` below provides.

#: How deep `![[Note]]` chains may nest before rendering a notice instead.
#: Not a correctness guard on its own -- `stack` already makes a true cycle
#: impossible -- but a diamond (A embeds B and C, both embedding D...) can
#: still fan out into a lot of rendering without ever repeating a page, and a
#: reader has no use for a page assembled ten levels deep either way.
MAX_EMBED_DEPTH = 3

#: A single line consisting of nothing but `![[...]]`. Obsidian treats an
#: embed alone on its line as a BLOCK embed (the note's content is spliced
#: into the document) and an embed sitting inside a sentence as an inline
#: one. Only the block form transcludes here; see `render_embed`'s comment on
#: why the inline form stays a link.
#: Same tempered heading/display classes as `_WIKILINK_PATTERN`/
#: `_EMBED_PATTERN` above -- a block embed has to accept exactly the link
#: shapes the inline forms do, or `![[Page#a [b] c]]` alone on its line
#: silently stops transcluding and falls through as literal text.
#:
#: The pattern itself is `markup.EMBED_BLOCK_PATTERN`, not a copy: round 50
#: gave `markup._split_into_scan_chunks()` a chunk boundary here, and the
#: extractors can only agree with this rule about where a block starts if
#: they are asking the same question with the same regex.
_EMBED_BLOCK_RE = re.compile(EMBED_BLOCK_PATTERN, re.M)


class _EmbedContext:
    """What the embed renderer needs beyond the markdown it is handed.

    `source` is what makes transclusion possible at all: `render.py` is
    otherwise storage-agnostic (it only ever receives `known_paths`), and
    reading another page's markdown is a storage operation. Injecting it as a
    callable keeps that direction of dependency -- `routers/views.py` supplies
    one backed by `WikiStorage`, and every existing caller that passes nothing
    keeps the old link-only behaviour, which is what lets this land without
    touching the API surface everything else already uses.

    `stack` is the cycle guard: the (path, fragment) identity of every embed
    currently being rendered up the call chain. A page that embeds itself --
    directly, or through any number of intermediates -- finds its own key
    already on the stack and renders a notice instead of recursing forever.

    `expansions` is an optional one-element list, shared down the whole render,
    counting how many embeds are left to expand. `stack` bounds DEPTH; nothing
    bounded BREADTH, and a same-document `![[#Heading]]` never reaches `source`
    at all -- so a caller budgeting by bytes read (the orphan scan) could not
    see it. None means unbounded, which is what ordinary page rendering uses.

    `wiki` is what plugins are called with and found in. Without one, macros
    and plugin fences stay the text they are.
    """

    __slots__ = ("source", "stack", "body", "expansions", "wiki")

    def __init__(
        self,
        source=None,
        stack: tuple[str, ...] = (),
        body: str = "",
        expansions: list[int] | None = None,
        wiki: Wiki | None = None,
    ) -> None:
        self.source = source
        self.wiki = wiki
        self.stack = stack
        self.expansions = expansions
        # The document currently being rendered, so a same-note embed
        # (`![[#Heading]]`) has something to slice a section out of -- there
        # is no page to read for that form.
        self.body = body


def _extract_section(body: str, heading: str) -> str | None:
    """The markdown under `heading`, up to the next heading of the same or a
    higher level -- what `![[Note#Heading]]` transcludes.

    Matched on the SLUG, not the raw text, so a link written with different
    spacing/punctuation than the heading still finds it, and so this agrees
    with the `#fragment` `_heading_fragment()` builds for the same input.

    Which lines are headings is `markup.atx_heading_line()`'s answer -- found
    auditing this in round 52. Both loops used `^(#{1,6})\\s+` anchored at
    column 0, so they saw only a heading with no container and no indent,
    while round 12's `_make_heading_id_hook()` above deliberately gives an
    `id` to a heading nested inside a blockquote, an Obsidian callout or a
    list item ("silently unreachable from a `[[Page#Heading]]` wikilink" is
    what it was written to fix). That fix reached the id half only, so the
    two halves disagreed in public: `[[Note#Section]]` navigated to such a
    heading and `![[Note#Section]]` answered "No such section" for the same
    heading on the same page, with nothing to suggest the container was the
    difference. `_extract_block()` beside it never had the restriction
    (`.search()`, not a column-0 match), so the two extractors disagreed
    with each other about nesting as well.

    A section found at blockquote DEPTH N ends where that quote does, not
    merely at the next same-or-higher heading: a blank line closes a
    blockquote per CommonMark, so `markup.blockquote_depth()` bounds the
    walk and the page's ordinary text after the callout is not swept into
    the quotation. A heading at a DIFFERENT depth is not a boundary at all,
    in either direction -- a `> # Quoted` inside a top-level section is part
    of it (as it always was: the old column-0 match could not see it either)
    and must not truncate it.
    """
    want = slugify_heading(heading)
    lines = body.split("\n")
    # Headings are looked for in a FENCE-MASKED copy and emitted from the
    # real one -- found auditing this in round 47, the same masked/source
    # split `markup._mask_indented_code_blocks` uses. Both loops below
    # used to run on `body` directly, so a `# comment` line inside a
    # ```` ```python ```` block counted as a heading: it ended the section
    # early (silently dropping the rest) and, because the cut landed
    # between the opening fence and its closer, the transcluded fragment
    # carried an UNCLOSED fence into the host document, where it swallowed
    # everything after the embed.
    #
    # `split("\n")`, NOT `splitlines()` -- found auditing this in round 48,
    # where this comment said `mask_fenced_blocks` is "length- and
    # line-preserving, so indices stay aligned with `lines`". It preserves
    # character OFFSETS (that is all markup.py asks of it: "the masked copy
    # is indexed by offsets computed against the real text"), not
    # `splitlines()`' LINE COUNT -- `splitlines()` also breaks on \x0b \x0c
    # \x1c \x1d \x1e \x85 U+2028 U+2029, and blanking a fenced line turns
    # any of those into a space, deleting a break from the masked copy
    # alone. `len(scan_lines) < len(lines)` followed and `scan_lines[i]`
    # below raised IndexError -- measured, a fenced block holding one
    # U+2028 made every `![[Note#B]]` of that file's LAST section answer
    # HTTP 500 for every reader. `\r` is not a route (`Path.read_text` and
    # `LocalFileStorage._without_cr` both fold it) and `schemas.py` rejects
    # the rest on `PUT /pages`, but the vault is edited out of band by
    # design. `split("\n")` also matches the renderer this has to agree
    # with: mistune normalizes to `\n` and splits on nothing else, and
    # `mask_fenced_blocks` itself is written on `text.split("\n")`.
    scan_lines = mask_fenced_blocks(body).split("\n")
    for i, scan_line in enumerate(scan_lines):
        found = atx_heading_line(scan_line)
        if found is not None and slugify_heading(found[2]) == want:
            start, (depth, level, _text) = i, found
            break
    else:
        return None
    out = [lines[start]]
    for i in range(start + 1, len(lines)):
        if depth and blockquote_depth(scan_lines[i]) < depth:
            break
        found = atx_heading_line(scan_lines[i])
        if found is not None and found[0] == depth and found[1] <= level:
            break
        out.append(lines[i])
    return "\n".join(out).strip("\n")


#: The `^block-id` marker at the very end of a line. Built from
#: `blockref.BLOCK_ID_MARKER`, not from a second hand-written copy -- found
#: auditing this in round 47: the copy that used to live here was
#: `[^\W_][\w-]*`, missing `COMBINING_MARK_CHAR_CLASS_RANGES`, so `\w` (which
#: matches no Mn/Mc/Me codepoint) stopped the run at the first combining mark
#: and `[ \t]*$` could then never be reached -- the WHOLE match failed. An id
#: like `^café` typed on macOS (NFD) or `^שָׁלוֹם` therefore got its id from
#: blockref.py and navigated fine from `[[Page#^id]]`, while `![[Page#^id]]`
#: answered "No such block" for a block that plainly exists.
_BLOCK_MARKER_RE = re.compile(BLOCK_ID_MARKER + r"[ \t]*$")


def _extract_block(body: str, block_id: str) -> str | None:
    """The single block carrying a trailing `^block-id` marker -- what
    `![[Note#^block-id]]` transcludes.

    The unit really is the BLOCK, not the marker's own physical line -- found
    auditing this in round 47. blockref.py hangs the id on the whole `<p>`, so
    a marker ending a hard-wrapped paragraph names every line of it, and
    `[[Note#^id]]` highlights all of them; returning only the last line
    transcluded a sentence fragment, with no notice, as if it were the whole
    referenced block. docs/SPEC.md §5.3.2's Tier 3 note pins the unit as a
    paragraph ("범위는 문단만"), and only the `^id` marker itself is stripped.

    Where that block BEGINS is `markup.block_span_at()`'s answer, not a blank
    line -- found auditing this in round 48, when this sentence said the block
    was "delimited by blank lines" and the walk back stepped over only a
    LEADING run of ATX headings. Both halves were wrong in the same direction:
    an interrupting ATX heading, a setext heading, a GFM table, a thematic
    break and (round 49) a CommonMark §4.6 type-1..5 raw HTML block -- a
    `<!-- ... -->`, `<pre>...</pre>`, `<!DOCTYPE ...>`, `<?...?>` or
    `<![CDATA[ ... ]]>` line -- all abut a paragraph with no blank line
    between them, and each was transcluded along with it -- carrying blocks
    that hold no `^id` at all into the host document, and with a setext title
    the source page's own `<h1>` besides, the same shape views.py:370 was
    fixed for in round 47. The list read as four for one round and was five;
    it is asking `block_span_at()` (`block_start_at()`'s own answer, plus the
    end) rather than hand-copying a line shape here that keeps the count from
    being this file's problem at all.

    Markers are looked for in a FENCE-MASKED copy and the text is emitted from
    the real one, the same split `_extract_section` uses above: a `^blk` inside
    a ```` ``` ```` block is never given an id by blockref either, and matching
    one there would now splice the block's UNCLOSED opening fence into the host
    document rather than merely returning the wrong line.

    Where it ENDS is that same splitter's answer, and the marker has to reach
    it -- found auditing this in round 52. blockref.py mints an id only when
    the marker run ends the whole rstripped paragraph (`_strip_block_id`:
    `if end == len(stripped)`), and this side asked only whether a marker
    ended a LINE. A `^blk` at the end of a NON-FINAL line of a hard-wrapped
    paragraph therefore has no id anywhere -- the source page renders it as
    literal visible text and `[[Note#^blk]]` navigates nowhere, both visible
    mistakes -- while `![[Note#^blk]]` returned `start .. marker`, i.e. the
    paragraph with everything after that line dropped, and presented it as a
    complete quotation with no notice. That is round 47's own defect
    reappearing from the other end, and it is the one shape here whose
    symptom is invisible from both pages. A setext heading is the same shape
    (the marker's line is the title, the underline follows it inside the
    block) and is refused with it.

    An ATX heading line is refused outright, for the other half of the same
    disagreement: blockref hangs ids on PARAGRAPHS, and `# Title ^blk` is a
    heading, so the marker is literal text carried into the heading's own
    slug (`id="title-blk"`) on the source page while the transclusion quoted
    `<h1 id="title">Title</h1>` -- different visible text from the page it
    cites. `markup.atx_heading_line()` is asked rather than a line shape
    written out here, the same reason `block_span_at()` is.

    What is left over-matched is a TIGHT list item (`- first ^blk`): the
    marker does end that block, and blockref assigns no id there because a
    tight item's content is a bare `block_text` token with no `<p>` to hang
    one on (its module docstring, and AGENTS.md's gotcha). Nothing in the
    raw lines tells a tight item from a loose one -- that is decided by
    blank lines between SIBLING items, elsewhere in the list -- and a rule
    that guessed wrong would refuse a loose item's block reference, which is
    a real and supported one. So the residual is one non-truncating
    disagreement (the marker is stripped from a quotation the reader
    otherwise gets whole) rather than a guess that can drop live content.

    Compared under NFC for the same reason `_heading_fragment` normalizes the
    id it puts in a fragment: a marker written in one Unicode composition and
    a link typed in another are the same id to a reader.
    """
    want = unicodedata.normalize("NFC", block_id)
    # `split("\n")`, not `splitlines()`, for the reason `_extract_section`
    # records above -- and here the marker's own OFFSET is what is carried
    # forward, so the two views cannot shear apart at all.
    masked = mask_fenced_blocks(body)
    offset = 0
    for scan_line in masked.split("\n"):
        line_start = offset
        offset += len(scan_line) + 1
        m = _BLOCK_MARKER_RE.search(scan_line)
        if m is None or unicodedata.normalize("NFC", m.group(1)) != want:
            continue
        if atx_heading_line(scan_line) is not None:
            continue
        # Block boundaries are read off the MASKED copy, which is what makes
        # a closed fence sitting directly above the paragraph a boundary too:
        # its lines are spaces there, i.e. blank lines to the splitter. The
        # text is still sliced out of the real `body`, which the mask is
        # offset-for-offset aligned with.
        block_start, block_end = block_span_at(masked, line_start)
        if masked[line_start + m.end() : block_end].strip():
            # The marker ends this LINE but not the BLOCK, so blockref never
            # gave it an id -- returning the text up to it would truncate.
            continue
        return body[block_start : line_start + m.start()].rstrip()
    return None


def _id_state(
    used_ids: set[str] | None,
    id_counters: dict[str, int] | None,
) -> tuple[set[str], dict[str, int]]:
    """Fresh id-dedup structures for a top-level render, or the caller's own
    for a transcluding one -- see `build_markdown`'s docstring for why they
    have to be shared. A helper only so `build_markdown` stays under the
    complexity limit this project lints for."""
    return (
        set(RESERVED_STRUCTURAL_IDS) if used_ids is None else used_ids,
        {} if id_counters is None else id_counters,
    )


def build_markdown(
    known_paths: list[str],
    *,
    embed: _EmbedContext | None = None,
    used_ids: set[str] | None = None,
    id_counters: dict[str, int] | None = None,
    alias_index: AliasIndex = None,
    asset_paths: list[str] | None = None,
    prebuilt_indexes: tuple[dict[str, list[str]], dict[str, list[str]] | None] | None = None,
) -> mistune.Markdown:
    """Builds a `mistune.Markdown` for one render call. See the module
    docstring for why this is built fresh per call rather than cached.

    `used_ids`/`id_counters` are passed in (rather than created here) by a
    transcluding render, so embedded content shares the HOST document's id
    space. Without that, a heading in an embedded note could be assigned the
    same `id` a heading in the host already has -- duplicate ids in one
    document, which is invalid HTML and makes `#fragment` links ambiguous.
    Sharing the structures `markup.unique_id` already dedupes against is the
    fix that needs no new machinery.
    """
    _patch_inline_fast_trigger_chars()
    _patch_table_rows()

    # Built ONCE here and shared by both plugins below, rather than each
    # independently calling `build_target_index(known_paths)` itself --
    # found auditing this in round 27: `_make_wikilink_renderer` and
    # `_make_embed_renderer` both register on EVERY `build_markdown()`
    # call (i.e. every `render_page_html()` call), so building the index
    # separately in each meant every render did the O(known_paths) index
    # build TWICE for the identical `known_paths` list -- see
    # `_make_wikilink_renderer`'s own comment for the full reasoning.
    #
    # `asset_index` is built once here for the same reason, from the same
    # builder -- `build_target_index()` indexes path suffixes and knows nothing
    # about `.md`, so an attachment list goes through unchanged. None (rather
    # than an empty index) when the caller supplied no list, so "backend cannot
    # enumerate attachments" stays distinguishable from "this Vault has none":
    # the first keeps literal paths, the second correctly resolves nothing.
    #
    # `prebuilt_indexes` lets a caller rendering MANY pages against ONE
    # unchanging corpus hand both in. Orphan detection renders every page in the
    # vault, and rebuilding them per page made that O(P^2) -- the same
    # complexity bug round 16 fixed one layer down for `resolve_target_path`,
    # reappearing a layer up. An ordinary single-page render passes nothing.
    path_index, asset_index = prebuilt_indexes or (
        build_target_index(known_paths),
        build_target_index(asset_paths) if asset_paths is not None else None,
    )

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
    # SURROUNDING document's own structural wrapper ids (templates/
    # base.html and templates/view_page.html), which this function has
    # no visibility into otherwise (it only ever sees `content_html`'s own
    # body, never the page shell it later gets embedded in).
    # Seeded fresh for a top-level render; handed down by a transcluding one
    # so host and embedded content dedupe ids against each other (see this
    # function's docstring).
    used_ids, id_counters = _id_state(used_ids, id_counters)

    def wikilink_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikilink", _WIKILINK_PATTERN, _parse_wikilink, before="link")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register("wikilink", _make_wikilink_renderer(path_index, alias_index))

    def embed_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikiembed", _EMBED_PATTERN, _parse_embed, before="link")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register("wikiembed", _make_embed_renderer(path_index, alias_index, asset_index))

    def embed_block_plugin(md: mistune.Markdown) -> None:
        # A BLOCK rule, separate from the inline one above, because a
        # transcluded note is block content (headings, paragraphs, lists) and
        # the inline renderer is constrained to inline-safe markup -- see
        # `render_embed`'s own comment.
        #
        # `before="table"`, not `before="paragraph"` -- found auditing this
        # in round 47. There IS no block rule named "paragraph" in mistune
        # (a paragraph is the unmatched-text fallback, not a rule), and
        # `Parser.insert_rule` swallows the resulting `ValueError` and
        # APPENDS instead, so this rule used to land LAST -- after the GFM
        # table plugin's `nptable`, whose `^ {0,3}\S[^\n]*\|[^\n]*$` matches
        # ANY line containing a `|`. Every whole-line embed carrying a
        # display alias (`![[Note|Alias]]`, `![[Note#Sec|Alias]]`) was
        # therefore claimed by `nptable`, which then failed to parse (no
        # alignment row) and fell back to a paragraph containing an INLINE
        # embed -- so it rendered as a labeled link while the same line
        # without the alias transcluded, contradicting docs/SPEC.md §5.3.5
        # ("줄 전체가 임베드일 때만 블록 트랜스클루전", with no alias
        # exception). `table` is registered by `_GFM_PLUGINS`, which is
        # applied before this plugin, so the name resolves and the insert
        # really happens; and `_EMBED_BLOCK_RE` requires the WHOLE line to
        # be the embed, so winning the tie can never steal a real table row.
        md.block.register("wikiembed_block", _EMBED_BLOCK_RE.pattern, _parse_embed_block, before="table")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register(
                "wikiembed_block",
                _make_embed_block_renderer(
                    path_index,
                    known_paths,
                    embed_ctx,
                    used_ids,
                    id_counters,
                    alias_index,
                    asset_index,
                    asset_paths,
                ),
            )

    def tag_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikitag", _TAG_PATTERN, _parse_tag, before="link")
        if md.renderer and md.renderer.NAME == "html":
            md.renderer.register("wikitag", render_tag)

    def comment_plugin(md: mistune.Markdown) -> None:
        md.inline.register("wikicomment", _COMMENT_PATTERN, _parse_comment, before="link")

    embed_ctx = embed or _EmbedContext()

    renderer = WikiHTMLRenderer(escape=True)
    renderer.path_index, renderer.alias_index, renderer.asset_index = path_index, alias_index, asset_index
    # Without a `wiki`, so what a plugin writes cannot call one.
    render_plain = partial(
        render_page_html,
        known_paths=known_paths,
        used_ids=used_ids,
        id_counters=id_counters,
        alias_index=alias_index,
        prebuilt_indexes=(path_index, asset_index),
    )
    renderer.wiki, renderer.render_plain = embed_ctx.wiki, render_plain
    md = mistune.create_markdown(
        # WikiHTMLRenderer, not the default "html" -> HTMLRenderer(escape=True)
        # shorthand: blockref.py's paragraph-id support and this module's own
        # mermaid block both need a real subclass override (see
        # BlockRefHTMLRenderer's docstring for why `renderer.register()`
        # can't do this for a token type HTMLRenderer already has a method
        # for -- `paragraph` and `block_code` are both such names).
        renderer=renderer,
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
            embed_block_plugin,
            embed_plugin,
            tag_plugin,
            comment_plugin,
            _macro_plugin(embed_ctx.wiki, render_plain),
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
    md.inline.specification["inline_html"] = INLINE_HTML_PATTERN
    md.before_render_hooks.append(_make_heading_id_hook(_make_heading_id_fn(used_ids, id_counters)))
    blockref(used_ids, id_counters)(md)
    return md


def render_page_html(
    body: str,
    known_paths: list[str],
    *,
    embed: _EmbedContext | None = None,
    used_ids: set[str] | None = None,
    id_counters: dict[str, int] | None = None,
    alias_index: AliasIndex = None,
    asset_paths: list[str] | None = None,
    prebuilt_indexes: tuple[dict[str, list[str]], dict[str, list[str]] | None] | None = None,
) -> str:
    """Renders a page's markdown *body* (frontmatter already split off via
    `markup.split_frontmatter`) to HTML. `known_paths` should be every page
    path in the wiki (e.g. `LocalFileStorage.list_page_paths()`), used to
    resolve wikilink targets.

    `embed` enables note transclusion. Omit it and a block `![[Note]]` renders
    as a labeled link, exactly as it did before transclusion existed -- which
    is what keeps every caller that has no storage in scope working unchanged.
    `routers/views.py` builds one with `page_source()` wired to the request's
    storage. The remaining keyword arguments are internal: a transcluding
    render passes its own id structures down so embedded content cannot
    collide with the host document's heading/block ids.

    `alias_index` is the frontmatter-`aliases:` fallback (docs/SPEC.md §8),
    and keeping this module storage-agnostic is exactly why it's a THUNK
    rather than a second `known_paths`-shaped argument. Aliases live in
    every page's frontmatter, so an eager parameter would force every
    caller -- including the many that only have a path list -- to read the
    whole wiki before they could render one page. A caller that can cheaply
    supply one passes it; everyone else passes nothing and gets today's
    filename-only resolution, unchanged. It is called at most once per
    render, and only if some target failed to resolve by filename first.

    `asset_paths` is the attachment equivalent of `known_paths` (e.g.
    `LocalFileStorage.list_asset_paths()`), used to turn `![[diagram.png]]`
    into the real Vault path the file sits at. Omit it and every attachment
    embed keeps today's behaviour of using the target text verbatim, which is
    correct only while attachments live at the Vault root -- so a caller that
    can enumerate them passes them, and one that cannot (a backend with no
    filesystem underneath) renders exactly as before rather than failing.
    It is an eager list rather than a thunk, unlike `alias_index`: a path
    listing is cheap, whereas an alias index means reading every page.
    """
    ctx = embed if embed is not None else _EmbedContext()
    # `body` is what a same-note `![[#Heading]]` slices its section out of, so
    # the context always carries the document currently being rendered.
    ctx = _EmbedContext(
        source=ctx.source, stack=ctx.stack, body=ctx.body or body, expansions=ctx.expansions, wiki=ctx.wiki
    )
    md = build_markdown(
        known_paths,
        embed=ctx,
        used_ids=used_ids,
        id_counters=id_counters,
        alias_index=alias_index,
        asset_paths=asset_paths,
        prebuilt_indexes=prebuilt_indexes,
    )
    return cast(str, md(body))


def render_headings_html(body: str) -> str:
    """A page's headings alone, as `render_page_html()` has them: with the same
    ids, so a link to one works. Transcluded headings are not among them.

    Half the cost of the page, which matters to a caller that wants every page's.
    """
    md = build_markdown([])

    def keep_headings(_md, state) -> None:
        def headings(tokens: list):
            for token in tokens:
                if token.get("type") == "heading":
                    yield token
                yield from headings(token.get("children") or [])

        state.tokens = list(headings(state.tokens))

    md.before_render_hooks.append(keep_headings)  # after the one that gives the ids
    return cast(str, md(body))


_TOC_HEADING_RE = re.compile(r'<h([23]) id="([^"]*)">(.*?)</h\1>', re.DOTALL)
_STRIP_TAGS_RE = re.compile(r"<[^>]+>")
_ALT_TEXT_RE = re.compile(r'alt="([^"]*)"')


def toc_items(content_html: str) -> list[dict]:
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


class EmbedExpansionsExhausted(Exception):  # noqa: N818 -- a signal, not an error state
    """A capped render hit its expansion limit. Only raised when a cap is set."""


def embed_context(source, max_expansions: int | None = None, wiki: Wiki | None = None) -> _EmbedContext:
    """Public constructor for the transclusion context -- `routers/views.py`
    passes a `source(path) -> str | None` reader backed by `WikiStorage`.

    `max_expansions` caps how many embeds one render will expand. Omit it for
    ordinary page rendering; the orphan scan passes one because it renders every
    page in the vault and a byte budget on the SOURCE cannot see a same-document
    `![[#Heading]]`, which never consults the source at all.

    `wiki` turns the plugins on. The orphan scan leaves them off.
    """
    return _EmbedContext(source=source, expansions=None if max_expansions is None else [max_expansions], wiki=wiki)
