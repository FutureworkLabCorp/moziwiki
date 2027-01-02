"""Obsidian-flavored markdown pieces that are safe to handle as raw-text
transforms: YAML frontmatter, and a standalone `[[...]]`/`#tag` extractor
used for backlinks and `PageRead.links`.

Design note: wikilinks/embeds/tags/comments are rendered via mistune
*inline plugins* (see `obsidian_inline.py`), not via regex substitution over
raw markdown text. A raw-text regex pass would also rewrite `[[not a link]]`
sitting inside a fenced code block, since it runs before mistune knows what
a code block even is — that's a correctness bug, not a style choice.

`extract_wikilinks`/`extract_tags` below ARE plain regex passes over raw
text, and that's fine here specifically because they don't feed HTML output:
they're only used to compute backlinks and the `links` field (§4.1/§4.3 of
docs/SPEC.md — deliberately on-the-fly, no persisted index). An
occasional false positive from text that happens to look like `[[...]]`
inside a code fence is a minor data-quality nit there, not a rendering bug.
"""

from __future__ import annotations

import logging
import re
import sys
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import cached_property
from html import unescape
from urllib.parse import quote, unquote, urljoin, urlsplit

import yaml
from mistune.block_parser import BLOCK_TAGS, PRE_TAGS, BlockParser
from mistune.helpers import HTML_ATTRIBUTES, HTML_TAGNAME, LINK_LABEL, parse_link_href, parse_link_title
from mistune.inline_parser import INLINE_HTML
from mistune.plugins.math import BLOCK_MATH_PATTERN, INLINE_MATH_PATTERN
from mistune.util import unikey

logger = logging.getLogger(__name__)

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(?P<yaml>.*?)\r?\n(?:---|\.\.\.)[ \t]*\r?\n?", re.DOTALL)

# Every character class below excludes `[`, not just `]`/`|`/`#` -- kept in
# sync with render.py's _WIKILINK_PATTERN/_EMBED_PATTERN, see that
# module's comment for the full ReDoS explanation (found auditing this in
# round 13: this exact character-class shape, independently duplicated
# here, has the identical catastrophic-backtracking bug -- verified
# separately, extract_wikilinks('[['*8000 + 'x') alone took ~4.4s before
# this fix). This function is reachable from
# LocalFileStorage.get_backlinks()/get_link_graph(), both of which
# re-scan every page's raw content on every single request (this
# project's "compute-on-the-fly, no persisted index" design) -- so a
# quadratic blowup here doesn't just slow this one function down, it
# hangs every page view and the site-wide graph views for as long as one
# pathological page exists anywhere in the wiki.
#
# heading/display groups use `*`, not `+` -- see render.py's
# _WIKILINK_PATTERN/_EMBED_PATTERN comment for why (round 18: `[[Page|]]`/
# `[[Page#]]`, a real trailing-empty-segment input, used to fail this
# regex entirely instead of matching with an empty captured group).
#
# ...and the HEADING/DISPLAY groups (only those -- see below) now admit a
# single `[`/`]`, via the TEMPERED alternations shared from
# `WIKILINK_TEXT_*` -- found auditing this in round 45. The blanket `[`
# exclusion was round 13's ReDoS fix, but it was applied to all three
# groups when only `target`'s exclusion is what actually makes the
# unterminated-`[[` blowup fail fast, and it silently killed a real,
# ordinary link shape this wiki's own content uses: a heading containing
# bracketed prose, e.g.
# ``[[Project-Goal#2.1 제품 문서의 `[확인됨]` 표기 전수 대조|§2.1]]``
# (wiki_data/linkbrain/Agent-Slug-Naming.md). Neither this regex nor
# render.py's matched it, so the link never became an edge AND the reader
# was shown the raw `[[...]]` source text mid-sentence. Obsidian links it.
# Public (no leading underscore) for the same reason
# `COMBINING_MARK_CHAR_CLASS_RANGES` below is: render.py builds the mistune
# side of these same three groups and MUST stay byte-identical to this
# module's own scan, so the classes are shared as one definition rather
# than hand-copied into a second file that can drift.
WIKILINK_TEXT_HEADING = r"(?:[^\]\[|]|\](?!\])|\[(?!\[))"
WIKILINK_TEXT_DISPLAY = r"(?:[^\]\[]|\](?!\])|\[(?!\[))"
# `target` keeps the strict `[^\]|#\[]+` class ON PURPOSE: it is the group
# the ReDoS test (`'[['*8000 + 'x'`) actually exercises -- a `[` right
# after `[[` has to fail the match IMMEDIATELY at every candidate start
# position, not after an O(n) backtrack. The tempered classes above are
# safe for the other two because their alternatives are mutually
# exclusive (exactly one branch can match any given character), so there
# is no ambiguity to backtrack through, and `\[(?!\[)` still refuses to
# run past the next `[[` -- which bounds each start position's scan to
# the gap before the next one, keeping the whole scan linear. A page path
# cannot contain a bracket anyway, so `target` loses nothing.
_WIKILINK_RE = re.compile(
    r"(?P<embed>!)?\[\[(?P<target>[^\]|#\[]+)"
    r"(?:#(?P<heading>" + WIKILINK_TEXT_HEADING + r"*))?"
    r"(?:\|(?P<display>" + WIKILINK_TEXT_DISPLAY + r"*))?\]\]",
)

#: A single line consisting of nothing but `![[...]]` -- Obsidian's BLOCK
#: embed, and since round 47 a real mistune BLOCK rule (render.py's
#: `embed_block_plugin`, registered `before="table"`), so it interrupts an
#: open paragraph and ends the one before it.
#:
#: Public, and defined HERE rather than in render.py, for the same reason
#: `WIKILINK_TEXT_HEADING` above is: render.py compiles this exact pattern
#: to register the rule and `_split_into_scan_chunks()` needs the identical
#: line shape to put a chunk boundary where that rule really makes one.
#: Round 50, and the boundary was missing: a `%%` on the line before and a
#: `%%` on the line after paired up inside one chunk, so `%%\n![[Note]]\n%%`
#: scanned as a hidden comment while the renderer -- which cannot pair them
#: across the block -- showed the embed and two literal `%%` lines.
EMBED_BLOCK_PATTERN = (
    r"^ {0,3}!\[\[(?P<eb_target>[^\]|#\[]*)"
    r"(?:#(?P<eb_heading>" + WIKILINK_TEXT_HEADING + r"*))?"
    r"(?:\|(?P<eb_display>" + WIKILINK_TEXT_DISPLAY + r"*))?\]\][ \t]*$"
)

#: A macro call, `<<RecentChanges(10)>>` (`plugins.py`), spelled as MoinMoin and
#: Gollum do. The parentheses are required: GitHub reads a bare `<<TOC>>` as an
#: HTML tag and drops it. What they hold is the plugin's, so no link or tag is
#: in there. It has no `<` or `>`, which keeps a run of unclosed calls linear.
MACRO_PATTERN = r"<<(?P<macro_name>[^\W\d_]\w*)\((?P<macro_args>[^<>\n]*)\)>>"
MACRO_BLOCK_PATTERN = r"^ {0,3}" + MACRO_PATTERN + r"[ \t]*$"

#: The two whole-line block rules, compiled for a SINGLE line (no `re.M`) --
#: what the chunk splitter asks of each line in turn.
_EMBED_BLOCK_LINE_RE = re.compile(f"{EMBED_BLOCK_PATTERN}|{MACRO_BLOCK_PATTERN}")

# Kept in sync with render.py's own identical `_COMMENT_PATTERN` -- can't
# just import it from there (render.py already imports FROM this module,
# so the reverse import would be circular; and render.py's own version is
# a plain `str` pattern meant for mistune's inline-plugin registration, not
# a compiled `re.Pattern`, so sharing one object wouldn't even fit both use
# sites). `(?s:...)` scopes DOTALL to just the inner `.`, matching
# render.py's own reasoning for why: a `%%...%%` comment spanning a blank
# line is real, explicitly-supported Obsidian syntax (docs/SPEC.md §5.3.2),
# not just a single-line construct.
_COMMENT_RE = re.compile(r"%%(?s:.*?)%%")

# `mistune.plugins.math`'s OWN pattern string, imported rather than
# hand-duplicated -- found auditing this in round 32: mistune's inline math
# rule (registered `before="codespan"` in render.py's `_build_markdown()`)
# triggers on `$` and its `math_text` character class ([^$\\\n]) tolerates
# `[`, `]`, and `#` -- so for `$[[Target]]$` or `$x + #foo$`, mistune's own
# leftmost-trigger-wins inline scan lets math consume the WHOLE span as an
# opaque, HTML-escaped `<span class="math">`/`<div class="math">`, and
# neither a wikilink nor a wikitag token is ever emitted there. Before this
# fix, `_scan_real_content()` had zero awareness of math syntax, so
# `extract_wikilinks()`/`extract_tags()` still matched and reported
# `[[Target]]`/`#foo` as real -- causing phantom entries in
# `PageRead.links`, `get_backlinks()`/`get_link_graph()`, and
# `tag_view()`'s membership check for a page that, once actually rendered,
# never displays a clickable link/tag anywhere -- it's purely inert math
# source text. Importing the pattern string directly (the same way
# render.py already imports `math_in_list`/`math_in_quote` from this exact
# module) means this can never independently drift out of sync with
# whatever the real renderer's math rule actually matches, the same
# "kept in sync" concern `_COMMENT_RE`'s own comment raises about
# `render.py`'s parallel copy (there, an import isn't possible due to a
# circular dependency; here, mistune is a third-party module, so no such
# cycle exists). Covers inline `$...$`, backtick-quoted inline math
# (`` $`...`$ ``), and `$$...$$` wherever it appears -- including a
# multi-line `$$...$$` BLOCK span, even though mistune actually consumes
# that one at the block-parsing stage (before inline scanning even starts)
# rather than via this same inline rule: the negated character class
# `[^$\\]` inside the `$$...$$` alternative already matches embedded
# newlines with no `re.DOTALL` needed (unlike `.`, a negated class isn't
# affected by that flag), so the practical outcome -- no wikilink/tag
# reported from inside the span -- is identical either way, which is all
# this raw-text extractor needs.
_MATH_RE = re.compile(INLINE_MATH_PATTERN)

#: mistune's OWN inline-HTML pattern, imported rather than hand-copied for
#: the same reason `INLINE_MATH_PATTERN` and `BLOCK_TAGS`/`PRE_TAGS` above
#: are -- found auditing this in round 48. Every alternative in it is a
#: token mistune's inline scanner consumes WHOLE: an HTML comment, a
#: processing instruction, a declaration, a CDATA section, and an open/close
#: tag. Inline markdown is never parsed inside one: the renderer leaves a
#: comment out and escapes the rest, so `<!-- [[Kappa]] #alpha -->` has no
#: `<a>` of any kind -- while these extractors
#: read live wikilink and tag syntax straight out of it and fed
#: `check_links`/`/graph`/`/tags/<tag>` a link and a tag no reader can find
#: anywhere on the page. Commenting a link out with `<!-- -->` is the
#: standard mechanism in GitHub-Wiki-sourced markdown, which is where ~110
#: of this vault's pages came from (`%%...%%` is Obsidian-only).
#:
#: An OPEN/CLOSE TAG is only the tag itself -- `<b>[[A]]</b>` really does
#: render a live link between them, and blanking `<b>` and `</b>` leaves it
#: exactly where it was. The four opaque kinds are what carried the
#: phantoms: measured, `<b class="[[A]]">`, `<?php [[A]] ?>`,
#: `<!DOCTYPE [[A]]>` and `<![CDATA[ [[A]] ]]>` all render as literal text
#: and all reported a link.
#:
#: A line that STARTS with `<!--` is a CommonMark §4.6 type-2 HTML BLOCK,
#: so the whole of the line carrying its `-->` is raw HTML too, and
#: `<!-- x --> [[A]]` renders that trailing link literally as well. This
#: comment said that case was "deliberately left as a phantom", on the
#: ground that "recognizing the block's tail would mean masking past a
#: closer this inline pattern stops at, which is the direction that DELETES
#: a real link" -- round 49 measured the opposite, and the block's tail is
#: recognized now (`_RAW_HTML_BLOCK_KINDS`). Four of these alternatives
#: match ACROSS newlines, and the open-tag alternative's `"[^"]*?"` admits
#: one too, while `_split_into_scan_chunks()` had no boundary at a raw-HTML
#: block AT ALL. So a token opened in one paragraph ran past a block
#: boundary the renderer really makes and blanked everything to a closer
#: three blocks later: `"Note <!-- x\n<!DOCTYPE html>\n"
#: "[[Real Page]] #realtag -->\n"` renders three paragraphs, the last
#: carrying a live wikilink and a live tag, and both extractors returned
#: nothing. The DELETION was the state without the boundary, not with it.
#:
#: With one addition: mistune's comment cannot hold `--`, and GitHub's can. The
#: renderer uses this pattern too. Stopping at the next opener keeps it linear.
INLINE_HTML_PATTERN = r"<!--(?!>|->)(?:(?!<!--|-->)[\s\S])*-->|" + INLINE_HTML
_INLINE_HTML_RE = re.compile(INLINE_HTML_PATTERN)

# Combines `_WIKILINK_RE`/`_COMMENT_RE`/`_MATH_RE`/`_INLINE_HTML_RE` into
# ONE alternation, scanned via a SINGLE `finditer()` pass in
# `_scan_real_content()` below -- NOT independent `.search(text, pos)`
# calls per loop iteration, which an
# earlier version of this fix used and which reintroduced exactly the
# class of O(n^2) blowup round 13 already fixed elsewhere in this module
# (see `_WIKILINK_RE`'s own comment): for adversarial content containing
# many comment-openers but no `[` anywhere at all (or vice versa), each
# iteration's "no match" search for the OTHER pattern had to re-scan the
# entire remaining text from scratch before concluding it never matches --
# repeated over many small-match iterations, that's quadratic, not linear.
# Measured directly: `'%%' * 8000 + 'x'` (16KB) took ~0.72s with the two-
# separate-searches version -- unacceptable given this app's own ~20MB
# content cap (schemas.py) extrapolates that to effectively unbounded.
# A single combined-alternation regex, scanned once via `finditer()`,
# advances through the text exactly once (the same complexity class
# `_WIKILINK_RE`/`_COMMENT_RE`/`_MATH_RE` already each have on their own),
# matching `_WIKILINK_RE`'s own comment: "a quadratic blowup here doesn't
# just slow this one function down" -- both `extract_wikilinks()`/
# `extract_tags()` are reachable from `get_backlinks()`/`get_link_graph()`,
# which re-scan every page's raw content on every request. Group names are
# unique across all four halves (`_COMMENT_RE` and `_INLINE_HTML_RE` define
# none -- every group in mistune's own inline-HTML pattern is `(?:...)`;
# `_MATH_RE`'s own `display_math_text`/`backtick_math_marker`/
# `backtick_math_text`/`math_text` don't collide with `_WIKILINK_RE`'s
# `embed`/`target`/`heading`/`display`), so `_WIKILINK_RE`'s own named
# groups still work unmodified on a match from this combined pattern --
# `m.group("target")` is `None` whenever the COMMENT, MATH or INLINE-HTML
# alternative matched instead, which is exactly how `_scan_range()` below
# distinguishes them. The comment and inline-HTML halves share one branch
# there on purpose: both mean the same thing to this scanner, an opaque
# span with no live wikilink or tag possible inside it.
_SCAN_RE = re.compile(
    "|".join((_WIKILINK_RE.pattern, _COMMENT_RE.pattern, _MATH_RE.pattern, _INLINE_HTML_RE.pattern, MACRO_PATTERN)),
)


# Approximate "does this line start a NEW CommonMark block" signals -- used
# by `_split_into_scan_chunks()` below to keep `_scan_range()` from ever
# scanning a `[[`/`%%`/`$` span across a boundary mistune's own real
# block-then-inline parsing would never let it cross (found auditing this
# in round 33). Deliberately NOT full CommonMark block-start fidelity --
# this module's own docstring already accepts a narrower, related
# approximation (no fenced-code-block awareness at all) as a "minor
# data-quality nit, not a rendering bug" for the identical reason: this
# is a raw-text extractor for backlinks/tags, not the renderer itself.
# Covers the block-interrupting constructs that don't require a blank
# line first (CommonMark: a heading, list item, or blockquote can
# interrupt an in-progress paragraph with no blank line at all), PLUS (as
# of round 42) thematic breaks and setext-heading underlines -- see
# `_THEMATIC_BREAK_RE`/`_SETEXT_UNDERLINE_RE` below for the full
# reasoning; TOP-LEVEL only, a documented narrower gap in the same
# accepted spirit as this function's other scope limits (no fenced-code-
# block awareness at all; `math_in_quote`/`math_in_list` block math not
# handled here either). 0-3 leading spaces tolerated per CommonMark's own
# allowance.
#
# ATX headings are split out on their own: a heading is ALWAYS exactly
# one line (CommonMark §4.2), so `_split_into_scan_chunks` also
# force-closes its chunk right after that one line -- unlike a list item,
# whose own paragraph content can legitimately continue across several
# MORE ordinary lines as the same block (no per-line re-chunking needed
# for those beyond the initial boundary).
#
# `^ {0,3}`, spaces only -- found auditing this in round 47, together with
# `_LIST_START_RE`/`_BLOCKQUOTE_RE` below, which had the identical defect.
# All three used to write `^[ \t]{0,3}`, while mistune's real block rules
# (`BlockParser.SPECIFICATION["atx_heading"]`/`["list"]`/`["block_quote"]`)
# all say `^ {0,3}` -- and CommonMark agrees, because a TAB advances to the
# next four-column stop, so a tab-indented line is never a block marker at
# all: it is indented code, or a lazy paragraph continuation. Believing
# `\t>` was a blockquote sent `_mask_indented_code_blocks()` down its
# blockquote-recursion branch instead of masking the line as the indented
# code mistune renders, leaking a `[[Link]]`/`#tag` out of a tab-indented
# code example as a phantom edge; believing `\t#`/`\t-` were block markers
# tore a chunk in half around a line that is ordinary paragraph text,
# DROPPING a real, rendered multi-line wikilink. `_LIST_MARKER_RE` (added
# for the same purpose one layer down) already had this right and spells
# out why in its own docstring.
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}(?=[ \t]|$)")

# Mirrors mistune's own `BlockParser.SPECIFICATION["setex_heading"]`
# pattern EXACTLY (`block_parser.py`, imported by string comparison, not
# by reference, since it's a plain module-level dict entry, not something
# this project's own dependency on mistune exposes as a stable public
# name the way `mistune.plugins.math.INLINE_MATH_PATTERN` is): a run of
# `=`/`-` characters -- NOT necessarily all the SAME character; verified
# directly against the real renderer that a mixed run like `=-=-` is a
# genuine setext underline too, heading level decided by whichever
# character the run happens to END with -- with only TRAILING whitespace
# tolerated (no interior gaps at all: "- - -" does NOT match this, see
# `_THEMATIC_BREAK_RE` below for why that shape is a thematic break
# instead, never a setext underline, confirmed directly).
#
# Found auditing this in round 42: `_split_into_scan_chunks()` had zero
# awareness that a setext-heading underline converts the paragraph
# directly above it into a heading (mirrors mistune's own
# `parse_setex_heading`: `if last_token and last_token["type"] ==
# "paragraph": ...convert it...`) -- so an unclosed `[[`/`%%` span left
# open on that paragraph's own line was allowed to keep matching straight
# THROUGH the underline into whatever followed, exactly the same failure
# shape rounds 33-41 already closed for every OTHER paragraph-interrupting
# construct this module already recognizes (blank line, ATX heading, list
# marker, blockquote marker). Confirmed directly against real mistune
# output: `"open bracket [[before\n===\nHeading]] should not merge #tag\n"`
# renders as a completely separate `<h1>open bracket [[before</h1>` (the
# unclosed `[[` stays inert LITERAL text -- mistune's inline parser only
# ever runs once per block, and this heading IS its own block) followed by
# an entirely unrelated `<p>Heading]] should not merge <a>#tag</a></p>` --
# no link anywhere -- while this scanner used to return ONE giant unsplit
# chunk spanning both, letting `extract_wikilinks()` fabricate a phantom
# multi-line `WikiLink(target='before\n===\nHeading', ...)`.
#
# TOP-LEVEL only -- deliberately NOT extended to a setext underline nested
# inside an open blockquote/list item, even though mistune's real parser
# DOES support that too (verified directly: `"> para\n> ===\n"` renders a
# real `<h1>` inside the `<blockquote>`) -- a narrower, documented gap in
# the same accepted spirit as this function's other scope limits (see the
# module comment above). A blockquote-prefixed underline line (e.g.
# `"> ==="`) never matches this regex at all (it requires the `=`/`-` run
# to start within the first 0-3 columns, and a real `>` marker there isn't
# one), so this omission causes no MISFIRE -- it just means this specific
# nested shape stays exactly as un-specially-recognized as it already was
# before this fix, not a regression.
#
# Checked ONLY when `chunk_start < line_start` (an open, unclosed span
# already exists on an EARLIER line) -- mirrors mistune's own
# `last_token["type"] == "paragraph"` gate exactly: this scanner's own
# "does an open chunk exist" state is the closest available proxy for
# "is there an open paragraph for this line to convert", the same
# approximation every other construct in this function already relies on.
# Critically, this must ALSO be checked against `prev_was_blockquote`
# (see the main loop below) before being trusted, NOT on its own --
# confirmed directly that a BARE (non-`>`-prefixed) `===`/`---` line
# immediately following an open BLOCKQUOTE paragraph, with no blank line,
# is a CommonMark "lazy continuation" of that blockquote's own paragraph
# (mistune's own `parse_setex_heading` explicitly excludes this exact
# position via `if state.cursor in state.lazy_line_starts: return None`,
# checked before it even looks at `last_token`) -- `"> quoted paragraph\n
# ===\nmore\n"` renders `===`/`more` as ordinary LITERAL TEXT still inside
# the SAME open blockquote paragraph, never converting anything to a
# heading at all. Naively trusting `chunk_start < line_start` alone here
# (without the `prev_was_blockquote` guard) would have been a genuine
# REGRESSION -- caught before landing by testing this exact edge case
# directly against real mistune output, not by assuming the "open chunk"
# proxy that already works for every other construct would also hold here.
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}[=-]+[ \t]*$")

# Mirrors mistune's own `BlockParser.SPECIFICATION["thematic_break"]`
# pattern EXACTLY: 3+ repetitions of the SAME character among `-`/`_`/`*`,
# each optionally followed by trailing whitespace, and nothing else on
# the line. Unlike `_SETEXT_UNDERLINE_RE` above, a thematic break can
# interrupt an open paragraph UNCONDITIONALLY (no "was there a paragraph
# open" gate at all in mistune's own rule) -- confirmed directly:
# `"para text\n***\nmore text\n"` always renders `<hr>` between two
# separate paragraphs, whether or not anything precedes it. It's also
# entirely self-contained (an `<hr>` has no inline content of its own to
# scan), so this function treats a matching line exactly like a blank
# line: excluded from every chunk, both the one before it (force-closed)
# and the one after (starts fresh on the NEXT line).
#
# Checked SEPARATELY from, and (in the main loop below) AFTER,
# `_SETEXT_UNDERLINE_RE` -- their patterns genuinely overlap for a
# solid, no-interior-gap run of `-` characters alone (e.g. plain `"---"`
# matches BOTH), and mistune's own precedence in that overlapping case is
# setext-wins-when-a-paragraph-is-open (confirmed directly:
# `"open bracket [[before\n---\nHeading]] ...\n"` renders an `<h2>`, not
# an `<hr>` -- the identical phantom-multi-line-link hazard
# `_SETEXT_UNDERLINE_RE`'s own docstring describes, just for the `-`
# variant of the same underline shape). A line with INTERIOR whitespace
# between its dashes (`"- - -"`) never matches `_SETEXT_UNDERLINE_RE` at
# all (that pattern requires a solid, ungapped `[=-]+` run) but DOES match
# THIS pattern, so it's unconditionally a thematic break regardless of
# precedence -- confirmed directly (`"para\n- - -\nmore\n"` renders
# `<hr>` even with an open paragraph immediately before it).
_THEMATIC_BREAK_RE = re.compile(r"^ {0,3}((?:-[ \t]*){3,}|(?:_[ \t]*){3,}|(?:\*[ \t]*){3,})$")

# One combined pattern (bullet OR ordered, as alternatives inside a single
# `.match()` call) rather than two separately-matched regexes -- found
# auditing this in round 38, see `_list_marker_interrupts_a_paragraph()`
# below for why: an earlier version of this fix's own two-regex split ran
# up to two independent `.match()` attempts against every single line in
# a document (one to ask "is this a list marker at all", a second,
# redundant one to ask "does it interrupt a paragraph"), regardless of
# whether the line was a list marker at all -- silently doubling this
# module's own per-line regex overhead for every non-list line too, and
# measurably regressing this module's own quadratic-blowup performance
# budget (test_markup.py's many-nested-headings test: ~15-20x wall-clock
# slowdown from constant-factor overhead alone, even though the underlying
# algorithm stayed linear, never quadratic). The ordered-marker's start
# VALUE is captured separately (`num`) -- see
# `_list_marker_interrupts_a_paragraph()` below for why it matters: unlike
# a bullet marker, an ordered marker's ability to force-close the
# scanner's current chunk depends on what number it starts at, not just
# its shape.
_LIST_START_RE = re.compile(r"^ {0,3}(?:(?P<bullet>[-*+])|(?P<num>\d{1,9})[.)])[ \t]")

# Blockquotes get their OWN separate pattern, not folded into
# `_LIST_START_RE` above -- found auditing this in round 34. Unlike a
# list marker (which always starts a brand-new list ITEM, hence a new
# block, every time it repeats), a `>` repeated on consecutive lines of
# an ALREADY-OPEN blockquote does NOT start a new block in CommonMark --
# it's simply the conventional way to continue the SAME paragraph across
# multiple lines (exactly how Obsidian's own editor inserts `>` when you
# press Enter inside a quote, and how every callout body -- callout.py's
# whole feature, since a callout IS a blockquote -- is written).
# `_split_into_scan_chunks` below tracks whether the PREVIOUS line was
# also a blockquote-marker line and, if so, treats a repeat as a
# continuation of the SAME chunk, not a new one -- round 33's own fix
# (which force-closed on EVERY line matching what was then one combined
# pattern) over-applied the "always start fresh" rule from list items to
# blockquotes too, silently tearing a `[[...]]`/`%%...%%` span that
# legitimately continues across two `>` lines into separate chunks --
# concretely: a real, rendered wikilink inside a multi-line callout body
# silently vanished from `PageRead.links`/backlinks/graph, and the mirror
# image (a genuinely HIDDEN tag inside a `%%...%%` comment spanning two
# `>` lines) leaked out as a phantom tag, since the torn-apart comment
# never actually "closed" within either half.
_BLOCKQUOTE_RE = re.compile(r"^ {0,3}>")

#: A line containing only (optional) whitespace -- a blank line always
#: ends whatever block precedes it, and never itself has any inline
#: content worth scanning.
_BLANK_LINE_RE = re.compile(r"^[ \t]*$")

# GFM table detection -- round 42, mirroring mistune's own
# `mistune.plugins.table` module (`TABLE_PATTERN`/`NP_TABLE_PATTERN`/the
# ALIGN_* patterns `_process_thead` checks each delimiter cell against)
# closely, not by import: like `block_parser.py`'s SPECIFICATION dict
# (see `_SETEXT_UNDERLINE_RE`'s own docstring), these are plain module-
# level constants inside a plugin file, not a name this project's own
# dependency on mistune treats as stable/public the way
# `mistune.plugins.math.INLINE_MATH_PATTERN` is (already imported
# elsewhere in this module).
#
# Found auditing this in round 42, the SAME failure shape as
# `_SETEXT_UNDERLINE_RE`/`_THEMATIC_BREAK_RE` just fixed for setext
# headings/thematic breaks (see those docstrings for the general pattern
# this module has now closed across FOUR paragraph-interrupting
# constructs): a GFM table (a header row immediately followed by a valid
# delimiter row, no blank line needed) can interrupt an open paragraph --
# confirmed directly against real mistune output -- but
# `_split_into_scan_chunks()` had zero awareness of table syntax at all,
# so an unclosed `[[`/`%%` span left open on the paragraph line
# immediately before a table was allowed to keep matching straight
# THROUGH the table's own header/delimiter/row syntax into whatever
# followed it, fabricating a phantom multi-line link/tag spanning all of
# it. Confirmed: `"open bracket [[before\nCol1 | Col2\n---|---\n
# Heading]] more #tag\n"` renders as three separate blocks (an ordinary
# paragraph, a genuine `<table>` with an EMPTY body -- "Heading]] more
# #tag" never becomes a row, since nothing interrupts a table's END the
# way its START can interrupt a paragraph -- and a final paragraph with a
# live `#tag`) with NO link anywhere, while this scanner used to return
# one giant unsplit chunk for the whole thing.
#
# UNLIKE the other three constructs, table CELLS genuinely DO get normal
# inline parsing in the real renderer (confirmed directly: `[[Real]]` and
# `#tag` inside a table cell render as real, live links/tags) -- so this
# fix does NOT exclude a table's own content from scanning the way a
# blank line/thematic break does. It only needs to force a boundary at
# the table's START (closing whatever was open before it) and its END
# (so content immediately after, with no blank line, isn't merged into
# it either) -- see `_split_into_scan_chunks()`'s own `table_open` state
# variable for how the table's OWN rows are then just left to extend the
# chunk normally, matching how the "well-formed, self-contained table"
# case already worked correctly even before this fix (the bug was
# specifically about content BEFORE/AFTER a table bleeding in/out, not
# about scanning WITHIN an already-correctly-bounded one).
#
# TOP-LEVEL only -- deliberately NOT extended to a table nested inside an
# open blockquote (even though mistune's `table_in_quote` plugin, enabled
# in this app's own `render.py`, DOES support that, confirmed directly),
# the identical narrower-scope trade-off `_SETEXT_UNDERLINE_RE`'s own
# docstring already makes for the same reason: correctly handling nested
# contexts would require re-verifying interaction with this function's
# existing `prev_was_blockquote`/`prev_blockquote_depth` tracking, a risk
# disproportionate to a single round's fix given this function's own
# heightened-scrutiny history. Enforced via `_TABLE_HEADER_CANDIDATE_RE`'s
# own guard against a leading `>` below.
_TABLE_PIPE_ROW_RE = re.compile(r"^ {0,3}\|[^\n]*\|[ \t]*$")
_TABLE_NP_ROW_RE = re.compile(r"^ {0,3}\S[^\n]*\|[^\n]*$")


def _is_table_row_shaped(line: str) -> bool:
    """True if `line` looks like it could be a GFM table row (header,
    delimiter, or data row) -- either mistune's pipe-leading style
    (`_TABLE_PIPE_ROW_RE`) or its "nptable" no-leading-pipe style
    (`_TABLE_NP_ROW_RE`). Used identically for detecting a fresh table's
    own HEADER candidate and for deciding whether an already-open table
    CONTINUES on a later line -- mistune's own two styles are checked the
    same way at both points (`parse_table`/`parse_nptable` in
    `mistune/plugins/table.py`), so one shared helper avoids the two
    checks silently drifting out of sync with each other."""
    return bool(_TABLE_PIPE_ROW_RE.match(line) or _TABLE_NP_ROW_RE.match(line))


# A candidate DELIMITER row: one or more pipe-separated cells, each cell
# either empty or shaped like a CommonMark/GFM table alignment marker
# (dashes, optionally colon-flanked on either/both ends) -- mirrors
# mistune's own ALIGN_CENTER/ALIGN_LEFT/ALIGN_RIGHT/ALIGN_NONE checks
# (table.py's `_process_thead`), collapsed into one pattern. Deliberately
# does NOT also verify the delimiter row has the SAME NUMBER of cells as
# the header row immediately above it the way mistune's own
# `_process_thead` does (rejecting the table entirely, cell-count
# mismatch and all) -- a narrower approximation, in the same accepted
# spirit as this function's other documented gaps (no fenced-code-block
# awareness at all; no exact CommonMark block-start fidelity anywhere in
# this function): this scanner only needs "is a genuine table boundary
# here", not full table-validity fidelity, and a cell-count mismatch this
# check misses either way still forces a REASONABLE boundary (just not
# necessarily in the exact spot mistune's own stricter rejection would
# have -- a bounded, narrow imprecision, not a correctness catastrophe).
#
# Checked via `_is_table_delimiter_row()` below, not this pattern alone --
# see that function's own docstring for why a bare pipe-less requirement
# is enforced separately in Python rather than folded into the regex
# itself.
_TABLE_DELIMITER_ROW_RE = re.compile(r"^ {0,3}\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$")


def _is_table_delimiter_row(line: str) -> bool:
    """True if `line` is shaped like a genuine GFM table delimiter row
    (`_TABLE_DELIMITER_ROW_RE`) AND actually contains at least one `|` --
    checked as a separate Python-level condition, not folded into the
    regex itself, specifically to avoid a real ambiguity with
    `_THEMATIC_BREAK_RE`/`_SETEXT_UNDERLINE_RE` (this module, both round
    42): `_TABLE_DELIMITER_ROW_RE`'s own pattern, on its own, would also
    match a bare, pipe-less `"---"` line (a single delimiter cell with no
    separator needed) -- but mistune's real table rule NEVER treats a
    delimiter row with zero pipes as valid (every genuine table header,
    pipe-style OR "nptable" style, requires at least one literal `|` to
    even be recognized as a header candidate in the first place -- see
    `_is_table_row_shaped()` -- so a delimiter row belonging to a real
    table always has one too). Without this extra check, a bare `"---"`
    immediately following an open paragraph could have been claimed by
    BOTH this function's table-start detection and
    `_SETEXT_UNDERLINE_RE`'s own setext-heading detection, an ambiguity
    that doesn't actually exist in mistune's real block parser (a
    genuine, pipe-containing table delimiter is never also a valid setext
    underline, and vice versa)."""
    return "|" in line and bool(_TABLE_DELIMITER_ROW_RE.match(line))


# Multi-line `$$...$$` BLOCK math delimiters, mirroring mistune's own
# `mistune.plugins.math.BLOCK_MATH_PATTERN` multi-line alternative EXACTLY
# (imported and split into its two per-line halves, not hand-derived --
# see `_split_into_scan_chunks()`'s own comment below for why this needs
# to match mistune's real block-level behavior precisely, not just this
# module's already-existing `_MATH_RE`, which only covers the INLINE
# math rule): a `$$` line opens the block with UP TO 3 leading spaces
# tolerated (CommonMark's usual allowance, same as every other block
# marker this module recognizes), but mistune's own closing alternative
# (`r"\n\$\$[ \t]*(?:\n|$)"`) requires the CLOSING `$$` at column 0 --
# NO leading-space tolerance at all -- verified directly against the real
# renderer: a closing `$$` line with even one leading space does NOT
# close the block; mistune keeps consuming lines until a truly
# column-0 `$$` line appears.
_MATH_BLOCK_OPEN_RE = re.compile(r"^ {0,3}\$\$[ \t]*$")
_MATH_BLOCK_CLOSE_RE = re.compile(r"^\$\$[ \t]*$")

# mistune's OWN `BLOCK_MATH_PATTERN`, imported rather than hand-copied for
# the same reason `INLINE_MATH_PATTERN`/`INLINE_HTML` above are -- found
# auditing this in round 49. That pattern has TWO alternatives and the two
# hand-written line shapes above model only the SECOND one (the multi-line
# `$$` ... `$$` block). The FIRST is a whole block on ONE line
# (`^ {0,3}\$\$...\$\$[ \t]*(?:\n|$)`), and it interrupts an open paragraph
# exactly like the multi-line form does -- so `_split_into_scan_chunks()`
# had no boundary where mistune really ends the paragraph, and `_MATH_RE`'s
# display alternative then paired an ordinary `$$` in the paragraph ABOVE
# with this block's own opening `$$` and consumed everything between as
# opaque math: measured on `"cost is $$100 per #seat and [[Real Page]]\n"
# "$$E=mc^2$$\n"`, the renderer draws a live tag and a live wikilink on the
# first line and both extractors returned nothing -- the DELETION direction
# this module's masking rules exist to avoid.
#
# Matched with `.match(line)` against ONE line and then distinguished by
# `group("math_text_single")`: the second alternative requires an embedded
# `\n`, so it can never match within a single line, which is what makes
# using the whole two-alternative constant here equivalent to slicing the
# first alternative out of it -- and slicing is exactly the drift importing
# it is meant to prevent.
_BLOCK_MATH_RE = re.compile(BLOCK_MATH_PATTERN)

# Finds the REAL (column-0-only) closing delimiter of a multi-line `$$`
# BLOCK math span from an arbitrary position within it -- mirrors
# mistune's own `BLOCK_MATH_PATTERN` closing alternative
# (`r"\n\$\$[ \t]*(?:\n|$)"`) exactly, but written as a `search()`-able
# pattern (a leading `\n` standing in for "start of a fresh line",
# `[ \t]*` for the trailing whitespace mistune's own alternative allows
# after the closing `$$`) rather than `_MATH_BLOCK_CLOSE_RE`'s per-line
# `^...$` shape, which needs `re.MULTILINE`/manual per-line iteration to
# search forward through a multi-line string the way this needs to.
# `(?=[ \t]*(?:\n|$))` is a lookahead, not a consuming group, so a
# match's own `.end()` lands right after the closing `$$` itself (matching
# `_MATH_RE`'s own inline-match end-position convention -- see
# `_scan_range()`'s use of this below), not after any trailing whitespace
# mistune's own closing alternative separately tolerates there, or the
# newline/EOF that follows it.
_MATH_BLOCK_CLOSE_SEARCH_RE = re.compile(r"\n\$\$(?=[ \t]*(?:\n|$))")

# Found while verifying `_split_into_scan_chunks()`'s own chunk-boundary
# fix in round 39, and CONFIRMED with a concrete repro in round 41 (as a
# genuinely separate bug from that chunk-boundary fix, not something it
# happens to also cover): `_MATH_RE`'s display alternative
# (`\$\$(?:[^$\\]|\\.)*?\$\$`) non-greedily matches through the NEAREST
# subsequent `$$` it finds, with zero awareness of the column-0-only rule
# `_MATH_BLOCK_OPEN_RE`/`_MATH_BLOCK_CLOSE_RE` (above) already encode for
# `_split_into_scan_chunks()`'s OWN, separate chunk-boundary decision.
# Once a chunk correctly stays unsplit at a leading-spaced FAKE closer
# (that fix's job), `_scan_range()` below used to still hand `_MATH_RE`
# the whole unsplit chunk and let it stop short at that same fake closer
# instead of the true, later, column-0 closing `$$` -- letting whatever
# sits between the fake and real closer (typically still-inert LaTeX
# source text, as far as mistune's real block math parser is concerned)
# fall through and get scanned as ordinary text after all, producing a
# phantom live wikilink/tag mistune's own renderer never shows anywhere
# (confirmed directly: mistune renders the ENTIRE span, fake closer and
# all, as one opaque, literally-escaped `<div class="math">`, no inline
# parsing of any kind inside it). Fixed in `_scan_range()` below: whenever
# `_MATH_RE`'s display alternative matches AND the line its own opening
# `$$` sits on is -- by itself -- a genuine `_MATH_BLOCK_OPEN_RE` block
# opener (not `$$...$$` appearing mid-line, ordinary single-line inline
# display math, which this regex's own non-greedy matching already
# handles correctly with no fake/real distinction to make), the match's
# effective end is independently re-derived via `_MATH_BLOCK_CLOSE_SEARCH_RE`
# instead of trusted from `_MATH_RE`'s own (fake-closer-stopping) match end.


def _list_marker_interrupts_a_paragraph(m: re.Match[str]) -> bool:
    """Given an already-`_LIST_START_RE`-matched `Match` object (NOT the
    line text itself -- see this function's own perf note below), True if
    that marker is one CommonMark lets interrupt an ALREADY-OPEN paragraph
    with no blank line first.

    Found auditing this in round 38: `_LIST_START_RE` used to match an
    ordered marker of ANY start value and unconditionally treat it as
    force-closing the scanner's current chunk -- but CommonMark's own
    paragraph-interruption rules (spec §5.2, "Lists"): a bullet marker
    (`-`/`*`/`+`) can ALWAYS interrupt an open paragraph; an ordered marker
    (`1.`/`2)`/...) can only do so when its start number is exactly `1` --
    "an ordered list starting with 0 or with a number other than 1 cannot
    interrupt a paragraph". Verified directly against mistune's real block
    parser: a line reading `5. text` immediately after an open paragraph
    line is swallowed as an ordinary CONTINUATION of that same paragraph
    (no new block starts at all -- the digits and period are just literal
    paragraph text), while `1. text` in the identical position DOES start
    a fresh list item, tearing the paragraph in two.

    Without this distinction, a genuine multi-line `[[...]]` wikilink or
    `%%...%%` comment whose second line happened to start with a non-1
    numbered marker (`5.`, `0)`, ...) got wrongly force-split into two
    scanner chunks even though mistune's real block parser never splits
    anything there at all -- producing exactly the two failure modes this
    module's docstring already describes for every other boundary type: a
    real, rendered `[[...]]` link silently vanishing from
    `extract_wikilinks()`/backlinks/the link graph (the two torn halves
    never re-form a complete match), or a real tag hidden inside a
    `%%...%%` comment leaking out as a phantom, apparently-live tag (the
    torn-apart comment never actually "closes" within either half).

    This governs whether such a marker force-closes an ALREADY-OPEN chunk;
    it says nothing about whether the marker can start a fresh list when
    there's no open paragraph in the first place -- both call sites below
    handle that separately (checking `chunk_start == line_start`, or
    simply not needing this function's answer at all).

    Takes the MATCH OBJECT, not the raw line text: an earlier version of
    this fix had this function (and a sibling "is this a list marker AT
    ALL" one) each run their OWN separate `.match()` call against separate
    bullet/ordered regexes, so a caller that needed to ask BOTH questions
    about the same line matched it twice -- and every call site here needs
    to ask "is this a list marker at all" before it can ask "does it
    interrupt", so that redundant second match ran on every single list-
    marker-shaped line in the whole document. Silently doubling this
    module's own per-line regex overhead measurably regressed its
    quadratic-blowup performance-regression test budget (test_markup.py's
    many-nested-headings test): ~15-20x wall-clock slowdown from
    constant-factor overhead alone, even though the underlying algorithm
    stayed linear, never quadratic. Taking the match object directly means
    each call site matches once and reuses that single result for both
    questions.
    """
    return m.group("bullet") is not None or int(m.group("num")) == 1


def _blockquote_line_opens_a_nested_block(line: str) -> bool:
    """True if a `>`-prefixed line's OWN content -- what's left after
    stripping its OUTERMOST blockquote marker -- itself opens a new block:
    a DEEPER nested blockquote (`> > ...`), a list item (`> - ...`), or a
    heading (`> # ...`). Found auditing this in round 35: round 34's
    "a repeated `>` line continues the same chunk" fix (see
    `_BLOCKQUOTE_RE`'s own comment) tested only whether a line ITSELF
    started with `>`, never what followed that marker -- but CommonMark
    lets a blockquote, list item, or heading interrupt an in-progress
    paragraph inside an ALREADY-OPEN blockquote exactly the same way it
    can at the top level (this is precisely how mistune's real block
    parser handles `> Some [[Pa\\n> > ge]] link\\n`: it strips the
    outer `>` from both lines, sees the SECOND line's remaining content
    itself starts with `>`, and opens a genuinely separate, deeper
    blockquote paragraph -- inline scanning never crosses that boundary).
    Without this, `_split_into_scan_chunks()` merged both lines into one
    chunk whenever the previous line was also a `>` line, letting an
    unclosed `[[` on the first line's paragraph keep matching against
    text that's actually inside a structurally distinct nested block --
    producing a phantom link with a garbage, quote-marker-polluted target
    in the mild case, and -- more severely -- silently swallowing a real,
    separately-rendered tag into that same phantom link's `heading`
    capture group in the worse case (`_WIKILINK_RE`'s `heading` group
    happily starts at any `#`), making a genuinely live, clickable
    `#tag` vanish from `extract_tags()`'s result entirely.

    CommonMark strips a leading `>` and AT MOST one following space/tab
    per blockquote level -- mirrored here by stripping the SAME one
    optional space/tab this function's own single-level check needs.
    Deliberately does not track exact nesting depth across MULTIPLE
    lines (a third line continuing a doubly-nested quote is treated as
    yet another fresh chunk rather than merged with the second) -- a
    conservative, safe imprecision (extra splitting, never extra
    merging) in the same spirit as this module's own already-accepted
    approximations (no fenced-code-block awareness, no thematic-break/
    setext-heading handling), not a new correctness risk.

    Always applies `_list_marker_interrupts_a_paragraph()`'s ordered-marker
    start-value restriction to a list-marker `rest`, never the unconditional
    "any list marker at all" case -- found auditing this in round 38: this
    function is only ever CALLED when the previous quote line was itself
    a blockquote continuation (see this function's own call site, which
    short-circuits past it entirely on the first line of a fresh quote),
    so `rest` is always potentially interrupting an already-open paragraph
    within the quote, never starting fresh with nothing to interrupt --
    exactly the case where CommonMark's "an ordered list starting with 0
    or with a number other than 1 cannot interrupt a paragraph" rule
    applies (see that function's own docstring for the full reasoning and
    repro).
    """
    rest = _strip_one_blockquote_level(line)
    if rest is None:
        return False
    if _ATX_HEADING_RE.match(rest):
        return True
    list_match = _LIST_START_RE.match(rest)
    if list_match is not None and _list_marker_interrupts_a_paragraph(list_match):
        return True
    return bool(_BLOCKQUOTE_RE.match(rest))


def _blockquote_line_is_nested_heading(line: str) -> bool:
    """True if a `>`-prefixed line's OWN content -- what's left after
    stripping its outermost blockquote marker -- is itself an ATX
    heading (e.g. `> # Heading text`). Found auditing this in round 37:
    `_blockquote_line_opens_a_nested_block()` above already detects this
    exact shape to decide whether the line should START a fresh chunk --
    but nothing forced the chunk to CLOSE again right after it, the way
    `_split_into_scan_chunks()`'s own `close_after_this_line` flag
    already does for a TOP-LEVEL heading (module comment above
    `_ATX_HEADING_RE`: "a heading is ALWAYS exactly one line"). That rule
    doesn't stop applying just because the heading is nested one level
    inside a blockquote -- CommonMark still closes the heading block
    after that one line and starts a genuinely separate block (a fresh
    paragraph) for whatever follows, exactly like at the top level; only
    the STARTING half of that behavior was implemented for the nested
    case, not the CLOSING half. Concretely, without this:
    `'> # Heading [[Pa\\n> ge]] link\\n'` merged the heading line and the
    following paragraph line into ONE chunk, letting an unclosed `[[` in
    the heading's own text keep matching straight into the next,
    structurally unrelated paragraph -- producing a phantom link with a
    garbage target -- and, more severely, could let a real, live tag or
    link that only exists within the HEADING's own one-line block (where
    a `%%`/`[[` trigger might never find its closing partner within that
    single line, and so renders as inert literal text) get silently
    swallowed by treating the merged multi-line span as if it completed
    on the following line instead.
    """
    rest = _strip_one_blockquote_level(line)
    return rest is not None and bool(_ATX_HEADING_RE.match(rest))


def _strip_one_blockquote_level(line: str) -> str | None:
    """Strips ONE level of blockquote marker (a leading `>` plus AT MOST
    one following space/tab, per CommonMark) from `line`, returning the
    remainder -- or `None` if `line` isn't a blockquote-marker line at
    all. Shared by `_blockquote_line_opens_a_nested_block()` above and
    `_blockquote_line_is_blank()` below (round 36), both of which need
    the identical stripping step before deciding what a REPEATED `>`
    line's own content means for chunk-splitting purposes.
    """
    m = _BLOCKQUOTE_RE.match(line)
    if not m:
        return None
    rest = line[m.end() :]
    if rest[:1] in (" ", "\t"):
        rest = rest[1:]
    return rest


def _blockquote_nesting_depth_and_rest(line: str) -> tuple[int, str]:
    """Repeatedly applies `_strip_one_blockquote_level()` to fully unwrap
    EVERY leading blockquote marker on `line`, returning `(depth, rest)`:
    how many `>` levels were stripped (0 if `line` isn't a blockquote
    line at all), and whatever's left after stripping all of them.

    Unlike `_strip_one_blockquote_level()` itself (a SINGLE level, used
    by `_blockquote_line_opens_a_nested_block()`/`_blockquote_line_is_blank()`
    above), this needs the line's TRUE total nesting depth -- found
    auditing this in round 39, added for the nested-callout check below.
    That check must tell "this line opens a genuinely NEW block one level
    DEEPER than whatever was already open" apart from "this line merely
    CONTINUES at a depth an earlier line already established" -- and a
    single-level strip can't make that distinction on its own: for a line
    already 2+ levels deep, stripping just one `>` still leaves another
    `>` in front of whatever text follows, indistinguishable from a
    genuinely fresh one-level-deeper block by a single-level check alone.

    This matters far more here than the existing single-level checks'
    own "doesn't track exact nesting depth, treated as an accepted,
    conservative imprecision" limitation (see
    `_blockquote_line_opens_a_nested_block()`'s own docstring): getting
    THAT check wrong only ever causes EXTRA chunk-splitting -- safe, since
    a multi-line span not merged is just scanned as separate single-line
    pieces, never silently discarded. The nested-callout check below
    instead EXCLUDES a line's content from scanning entirely when it
    fires, so getting IT wrong (treating an ordinary same-depth
    continuation line as a fresh nested callout) would silently hide
    real, live content instead of merely mis-grouping it -- a correctness
    bug, not just an imprecision.

    Bounded by `line`'s own length, not `text`'s as a whole (each `>`
    stripped is consumed, never re-examined) -- linear overall across a
    full `_split_into_scan_chunks()` scan, even for an adversarially
    deep-nested single line, not a source of quadratic blowup.
    """
    depth = 0
    rest = line
    while True:
        stripped = _strip_one_blockquote_level(rest)
        if stripped is None:
            return depth, rest
        depth += 1
        rest = stripped


def atx_heading_line(line: str) -> tuple[int, int, str] | None:
    """`(blockquote_depth, level, text)` if `line` is an ATX heading, else
    `None` -- the heading may sit inside any number of blockquote levels,
    which is what an Obsidian callout's body is.

    Public, and here rather than in render.py, for the same reason
    `block_start_at()`/`mask_fenced_blocks()` are: render.py has two halves
    that ask this question and each had its own hand-written answer.

    `_extract_section()` matched `^(#{1,6})\\s+` anchored at column 0, so it
    could not see a heading inside a blockquote, a callout or a list item --
    the very headings round 12 gave `_make_heading_id_hook()` so that
    `[[Note#Section]]` could reach them. The two halves then disagreed in
    public: the link navigated to the heading and `![[Note#Section]]`
    answered "No such section" for the same heading on the same page
    (round 52). It also refused CommonMark's 0-3 spaces of indentation and
    a heading with no text (`#` alone), both of which mistune renders as
    headings and one of which ends a section.

    `_extract_block()` needed the same predicate for the opposite reason:
    blockref.py assigns a paragraph id and a heading is not a paragraph, so
    a `^blk` ending a heading line has no id anywhere while the transclusion
    happily quoted the heading with the marker stripped -- different visible
    text from the page it claims to quote.
    """
    depth, rest = _blockquote_nesting_depth_and_rest(line)
    m = _ATX_HEADING_RE.match(rest)
    if m is None:
        return None
    return depth, len(m.group(0).lstrip(" ")), rest[m.end() :].strip()


def blockquote_depth(line: str) -> int:
    """How many `>` levels `line` opens with -- 0 for an ordinary line, and
    0 for a blank one, which is what ENDS a blockquote per CommonMark.

    The other half of what `atx_heading_line()` above gives `_extract_section()`:
    a heading found at depth N owns the lines that stay at depth N or deeper,
    and the section ends where the quote (or the callout) does. Without it a
    section transcluded out of a callout would run on into the page's ordinary
    text after it -- which is silently wrong content, strictly worse than the
    "No such section" notice that bug replaced.
    """
    return _blockquote_nesting_depth_and_rest(line)[0]


def _blockquote_line_is_blank(line: str) -> bool:
    """True if a `>`-prefixed line's OWN content -- what's left after
    stripping its outermost blockquote marker -- is itself blank (empty
    or whitespace-only). Found auditing this in round 36: per CommonMark,
    a bare `>` line (nothing, or only whitespace, after the marker) is
    equivalent to a BLANK line INSIDE the blockquote -- it terminates the
    blockquote's current paragraph, exactly the same boundary
    `_BLANK_LINE_RE` already enforces at the top level, just never
    checked for a REPEATED `>` line's own stripped content. Round 35's
    own "does this line open a NESTED block" check
    (`_blockquote_line_opens_a_nested_block`) only asked whether the
    stripped content matched a heading/list/blockquote pattern -- an
    EMPTY stripped content matches none of those, so a bare `>`
    continuation line used to be treated as an ordinary paragraph-
    continuation line (round 34's original fix), silently letting an
    open `[[`/`%%`/`$` span survive straight across it even though the
    real renderer treats it as a genuine paragraph break. Concretely:
    `'> [[Pa\\n>\\n> ge]] link\\n'` produced a phantom wikilink with a
    garbage, quote-marker-and-newline-polluted target, even though the
    real render never forms a link at all (the bare `>` ends paragraph 1
    with an unterminated `[[Pa`); and, more severely,
    `'> %%hidden\\n>\\n> #tag%%\\n'` made `extract_tags()` swallow a
    REAL, live, clickable `#tag` the real renderer actually shows,
    because the (wrongly merged) chunk looked like one complete
    `%%...%%` comment spanning all three lines.
    """
    rest = _strip_one_blockquote_level(line)
    return rest is not None and rest.strip() == ""


def _crlf_canonical(text: str) -> str:
    """Returns `text` with CRLF/CR line endings normalized -- SAME LENGTH.

    mistune normalizes before it parses anything (`Markdown.parse`:
    `s.replace("\\r\\n", "\\n").replace("\\r", "\\n")`), so every block shape
    this module has to agree with is decided on LF-only text in the real
    renderer. This module's own line patterns are all `$`-anchored over a
    `[ \\t]` class, so on CRLF content a blank line arrives as `"\\r"` and
    matches none of them -- `_BLANK_LINE_RE` least of all. Found auditing
    this in round 47: `_split_into_scan_chunks()` then never closed a chunk
    at a blank line and returned ONE chunk spanning paragraphs mistune
    keeps entirely separate, so a `%%...%%` comment appeared to close
    across a blank line and HID a real, rendered link, while a `[[` in one
    paragraph paired with a `]]` in the next and fabricated one.
    `_THEMATIC_BREAK_RE`, `_SETEXT_UNDERLINE_RE`, `_FENCE_CLOSE_RE`, the
    math-block and the table patterns all failed the same way.

    CRLF is not hypothetical here: `_FRONTMATTER_RE` matches `\\r?\\n` for
    the same reason, and `schemas.py` deliberately admits `\\r` so that
    Windows editors can write through the API. Content read from disk is
    LF-normalized by `Path.read_text()`'s universal newlines, so what this
    protects is every surface that scans the CALLER's in-memory string:
    `PageRead.links` on the POST/PUT response, and the MCP `check_links`
    tool.

    Length is preserved, the same contract `_blank_span()` and
    `_mask_footnote_definitions()` keep, so every offset computed against
    the original text stays valid: the `\\r` of a `\\r\\n` pair becomes a
    SPACE -- trailing whitespace, which every pattern here already
    tolerates and which strips out of a wikilink target exactly as the
    `\\r` did (`_STRIP_CHARS` holds both) -- and a LONE `\\r` becomes the
    `\\n` mistune makes of it.

    The `"\\r" not in text` bail-out keeps the overwhelmingly common
    LF-only case at one scan and no copy at all.
    """
    if "\r" not in text:
        return text
    return text.replace("\r\n", " \n").replace("\r", "\n")


def _nothing_is_open_above(lines: list[str], line_index: int) -> bool:
    """Whether `lines[line_index]` sits at the DOCUMENT's top level rather
    than continuing an open list item or blockquote paragraph. Round 50,
    and asked only of a whole-line `![[...]]`.

    `md.block.register()` adds a rule to the top-level rule set only:
    `BlockParser.__init__` takes `block_quote_rules`/`list_rules` as fixed
    name lists and defaults both to `DEFAULT_RULES`, so `wikiembed_block`
    is not among the rules a quote's or a list item's child state parses
    with. Measured, and it is visible in the output: a `![[Note]]` line
    directly under `- item` renders `<span class="wiki-embed-note">`
    INSIDE the `<li>`, one paragraph, while the same line after a BLANK
    one renders the block
    `<div class="wiki-embed ...">` after the list closes.

    So the walk goes back over the lines this one would be a LAZY
    CONTINUATION of and stops at the first that settles the question: a
    blank line or a one-line block (heading, thematic break, closing fence,
    another whole-line embed) means nothing is open; a blockquote marker or
    a list marker means this line is inside that container. Running out of
    lines means an ordinary top-level paragraph, which the embed rule does
    interrupt.

    Bounded by the distance back to the nearest such line, and every line
    that stops the walk is also one that starts a chunk -- so across a
    whole document the walks add up to one pass, not a quadratic one.

    The caller additionally requires column 0. `_EMBED_BLOCK_LINE_RE`
    allows the usual 1-3 spaces, but an indented embed after a blank line
    inside a LOOSE list is list content (a two-space-indented `![[Note]]`
    under `- item` and a blank line renders inline) and this walk cannot
    tell it from a top-level one.
    Declining there leaves the line exactly as it was before round 50.

    An OPEN raw-HTML block above is the third answer, and round 51 measured
    the gap: `md.block` is not consulted at all while one is open, so the
    embed rule cannot fire inside it -- `"<div>\\nx\\n![[Note]]\\n[[Alpha]] #realtag\\n"`
    is ONE escaped `block_html` token in mistune, and the boundary this
    function used to allow put the embed line at the head of a chunk that
    no longer started with the `<div>`, so `_mask_chunk()` never blanked it
    and both extractors read the whole block as live prose (a `/graph` edge
    nobody wrote, and `retarget_wikilinks()` rewriting text the reader can
    SEE). `pending_html` is why that is a FLAG and not a return: an opener
    only opens a block where a paragraph is not already open above it, so
    `"Intro\\n<span>\\n![[Note]]\\n"` really does embed (type 7 may not
    interrupt a paragraph) while `"<span>\\nx\\n![[Note]]\\n"` does not. The
    flag therefore tracks the EARLIEST line of the run, and the walk's own
    terminators are exactly the block starts that make that line an opener.
    The two openers are asked together rather than split by whether they
    interrupt a paragraph, because the shape that separates them
    (`"Intro\\n<div>\\n![[Note]]\\n"`, type 6, which does interrupt) is the
    documented top-level case `_split_into_scan_chunks()` never reaches
    either way: the chunk still starts at `Intro`, so nothing is blanked
    and the answer here changes no output at all (measured).
    """
    index = line_index - 1
    pending_html = False
    while index >= 0:
        above = lines[index]
        if not above.strip():
            return not pending_html
        if _BLOCKQUOTE_RE.match(above) or _LIST_START_RE.match(above):
            return False
        if (
            _ATX_HEADING_RE.match(above)
            or _THEMATIC_BREAK_RE.match(above)
            or _FENCE_CLOSE_RE.match(above)
            or _EMBED_BLOCK_LINE_RE.match(above)
        ):
            return not pending_html
        pending_html = bool(_HTML_BLOCK_OPEN_RE.match(above) or _HTML_TYPE7_OPEN_RE.match(above))
        index -= 1
    return not pending_html


def _split_into_scan_chunks(text: str) -> list[tuple[int, int]]:  # noqa: C901 -- round-36 bare-'>'-line boundary check added a branch
    """Splits `text` into `(start, end)` offset ranges, each one a single
    approximated CommonMark "block" of inline content -- so
    `_scan_real_content()` below can scan each block independently, the
    same way mistune's own inline parser is only ever invoked once per
    block, never across a block boundary. Found auditing this in round
    33: `_scan_range()` previously scanned the ENTIRE post-frontmatter
    body as one flat string, with zero awareness that a blank line, an
    ATX heading, a list item, or a blockquote marker always terminates
    any in-progress `[[`/`%%`/`$` span in the real renderer -- `_WIKILINK_RE`'s
    target/heading character classes, `_COMMENT_RE`'s `(?s:...)`-scoped
    DOTALL, and `_MATH_RE`'s multi-line-tolerant forms all happily match
    straight across those boundaries, producing results that diverge
    from what `render.py` actually renders in BOTH directions: a phantom
    link/tag from text spanning unrelated blocks (a forgotten `[[` with
    unrelated `]]` text appearing paragraphs later), or a live, rendered
    tag/link silently DROPPED because a `%%...%%`/`$...$` span that never
    actually completes within a single block gets mistaken for one that
    does, hiding real content underneath it.

    Skips blank lines entirely (no inline content is possible in one),
    and -- corrected in round 47, when the summary was found to still say
    "every other line becomes part of some chunk" -- three later branches
    exclude a NON-blank line the same way, each for a reason argued at its
    own site below: a thematic break (round 42), a bare `>` blank-quote
    line (round 36), and a callout's marker+title line (rounds 37/39).
    Nothing else is dropped, so a `#tag` on a `***` line or a `[[Link]]`
    in a `> [!note]` title is deliberately NOT scanned, exactly as if it
    sat on a blank line. A blank line, an ATX
    heading (always exactly its own one-line chunk), a list-item marker
    line, or the FIRST line of a blockquote always starts a fresh chunk;
    ordinary lines -- including every REPEATED blockquote-marker line
    continuing an already-open one (found auditing this in round 34, see
    `_BLOCKQUOTE_RE`'s own comment above) -- just extend the current one.
    This still lets `[[`/`%%`/`$` spans continue across ordinary line
    breaks WITHIN one block (real, explicitly-supported Obsidian/
    CommonMark behavior -- a paragraph, or a `%%...%%` comment, can
    legitimately span multiple lines with no blank line between them,
    including across consecutive `>`-prefixed lines of the same
    blockquote) -- only a genuine block boundary interrupts a span,
    matching the real renderer.
    """
    chunks: list[tuple[int, int]] = []
    chunk_start = 0
    pos = 0
    # True immediately after emitting an ATX heading line -- forces the
    # VERY NEXT line to start its own fresh chunk too, regardless of its
    # own shape, since a heading can never share a chunk with anything
    # that follows it (see this module-level comment above).
    close_after_this_line = False
    # The blockquote depth of an open CommonMark type-6/type-7 raw HTML
    # block whose OPENER is the current chunk's first line, or `None` --
    # round 51. `_mask_chunk()` blanks such a chunk, and the block runs to
    # the next BLANK line, but every boundary this function makes at an ATX
    # heading, a list marker, a blockquote line, a thematic break or a `$$`
    # cut the block in two: the lines after the boundary started a chunk
    # that no longer began with the opener, were never masked, and were
    # scanned as live prose although mistune emits the whole block as one
    # escaped `block_html` token. `"<br>\nSee [[Alpha]] and #realtag\n"` is
    # correctly silent and `"<br>\n# See [[Alpha]] and #realtag\n"` was not
    # -- same render, no anchor and no tag anywhere on the page, and
    # `retarget_wikilinks()` REWROTE the visible literal text. So no
    # boundary is made inside one. It ends at a blank line (type 6's and
    # type 7's real terminator) or where the quote depth DROPS BELOW the
    # opener's, because inside a quote mistune ends the block with the
    # quote and blanking past that is the deletion direction round 48
    # measured. Deeper is not an end: a `>` line inside a top-level block
    # is escaped raw text like every other line in it.
    html_block_depth: int | None = None
    # True whenever the line just processed was itself a blockquote-
    # marker line -- lets the next iteration tell "first `>` line of a
    # new quote" (starts a fresh chunk) apart from "another `>` line
    # continuing the one already open" (doesn't) -- see `_BLOCKQUOTE_RE`'s
    # own comment for why these two cases must be treated differently,
    # unlike list-item markers.
    prev_was_blockquote = False
    # The FULL nesting depth of the previous blockquote line (0 whenever
    # `prev_was_blockquote` is False) -- kept in lockstep with
    # `prev_was_blockquote` everywhere that flag is set. Only used by the
    # nested-callout check below (round 39); see
    # `_blockquote_nesting_depth_and_rest()`'s own docstring for why THAT
    # check specifically needs true depth, unlike every other blockquote-
    # related decision in this loop.
    prev_blockquote_depth = 0
    # True from the line right after a multi-line `$$` BLOCK math opener
    # through the line that closes it (inclusive) -- found auditing this
    # in round 39, see the comment on the check below for the full
    # reasoning. While this is True, NONE of this function's other
    # block-boundary logic runs at all for that line: no blank-line/
    # heading/list/blockquote/callout check, no `close_after_this_line`
    # handling -- every line inside an open math block is, as far as this
    # scanner is concerned, inert filler with exactly one job: watch for
    # the closing delimiter.
    math_block_open = False
    # True while inside an already-detected GFM table -- round 42, see
    # `_TABLE_PIPE_ROW_RE`'s own (module-level) docstring for the full
    # reasoning. UNLIKE `math_block_open` above, this does NOT bypass the
    # rest of this loop's logic while True -- a table row is ordinary,
    # scannable content (real wikilinks/tags DO render inside table
    # cells), it just needs the table's START and END to each force a
    # chunk boundary. See the check on this variable, near the top of the
    # loop below, for exactly how.
    table_open = False
    lines = text.split("\n")
    # Precomputed ONCE, in a single O(n) reverse pass, BEFORE the main
    # forward-scanning loop below -- `has_closer_at_or_after[i]` is True
    # iff some line at index `i` or later matches `_MATH_BLOCK_CLOSE_RE`.
    # Found auditing this in round 41: before this fix, `math_block_open`
    # (once set True by a `$$` opener line) was NEVER reset back to False
    # if no matching closer ever appeared before EOF -- every remaining
    # line in the document, however unrelated (blank lines, headings,
    # blockquotes, everything), hit this loop's very first check (below)
    # and was treated as inert "still inside the math span" filler,
    # PERMANENTLY, for the rest of the document -- collapsing everything
    # after an unclosed opener into one giant unsplit chunk and letting a
    # dangling `[[` before the opener pair with an unrelated `]]` inside a
    # totally unrelated LATER block (confirmed directly against real
    # mistune output: `"$\nopen bracket [[before\n\n# Heading]] ...\n"`
    # renders as two entirely separate, correctly-bounded blocks -- no
    # link anywhere -- while this scanner used to return exactly one
    # unsplit `(0, len(text))` chunk for it, and `extract_wikilinks()`
    # fabricated a phantom `WikiLink(target='before', heading='Heading')`
    # that render.py never produces).
    #
    # mistune's real behavior when a `$$` opener never finds a matching
    # closer: the block_math rule simply doesn't match there at all, so
    # the opener line falls through as ordinary paragraph text and
    # completely normal block-boundary detection resumes on the very next
    # line -- NOT "permanently stuck in a broken math state". Replicated
    # here by only ever setting `math_block_open = True` (below) when a
    # real closer is confirmed to exist somewhere later in the document.
    #
    # Precomputed ONCE up front rather than having each individual opener
    # line perform its own forward scan for a closer: for adversarial
    # input with many consecutive unclosed `$$` openers, each doing its
    # own "scan ahead to EOF looking for a closer" would compound into
    # O(n^2) total work across the document -- exactly the class of
    # self-introduced performance regression round 38 already had to
    # catch and fix once this session (`_split_into_scan_chunks` itself).
    # A single reverse pass keeps this whole precompute step O(n), same
    # asymptotic cost as the forward loop it feeds.
    has_closer_at_or_after = [False] * (len(lines) + 1)
    for _i in range(len(lines) - 1, -1, -1):
        has_closer_at_or_after[_i] = bool(_MATH_BLOCK_CLOSE_RE.match(lines[_i])) or has_closer_at_or_after[_i + 1]
    # Also precomputed ONCE, and for the same O(n)-not-O(n^2) reason -- see
    # `_raw_html_block_lines()` for the round-49 finding it closes.
    raw_html_lines = _raw_html_block_lines(lines)
    for line_index, line in enumerate(lines):
        line_start = pos
        line_end = pos + len(line)
        pos = line_end + 1  # account for the '\n' this split() consumed

        if math_block_open:
            # Deliberately the FIRST check in the loop body, ahead of
            # even `close_after_this_line` -- see this function's own
            # comment on `_MATH_BLOCK_OPEN_RE`/`_MATH_BLOCK_CLOSE_RE`
            # (module level) for mistune's exact block-math delimiter
            # shapes. `_MATH_RE`'s own module comment claims a multi-line
            # `$$...$$` span is safely handled without DOTALL because its
            # negated character class already matches embedded newlines --
            # true ONLY if `_scan_range()` ever sees the WHOLE span as one
            # contiguous unit. Before this fix, that assumption silently
            # broke the moment any INTERIOR line of a real, multi-line math
            # span happened to also look like a blank line, an ATX heading,
            # a list marker, or a blockquote marker: the chunk got torn
            # there like any other ordinary paragraph, `_MATH_RE` could no
            # longer match across that boundary, and `_WIKILINK_RE`/
            # `_TAG_RE` were then free to match inert LaTeX source text
            # (e.g. `# not a heading, just math [[HiddenMath]]` INSIDE a
            # `$$...$$` block) as if it were live wikilink/tag syntax --
            # even though mistune renders the entire span as one opaque,
            # literally-escaped `<div class="math">` with no inline parsing
            # inside it whatsoever.
            if _MATH_BLOCK_CLOSE_RE.match(line):
                math_block_open = False
            continue

        if close_after_this_line:
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = line_start
            close_after_this_line = False

        if html_block_depth is not None:
            html_depth, html_rest = _blockquote_nesting_depth_and_rest(line)
            if html_depth >= html_block_depth and html_rest.strip():
                continue
            html_block_depth = None

        if _BLANK_LINE_RE.match(line):
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = min(line_end + 1, len(text))
            prev_was_blockquote = False
            prev_blockquote_depth = 0
            continue

        if _blockquote_line_is_blank(line):
            # A bare `>` line (nothing, or only whitespace, after the
            # marker) is equivalent to a blank line INSIDE the blockquote
            # -- found auditing this in round 36, see
            # `_blockquote_line_is_blank()`'s own docstring. Handled
            # exactly the same way a genuine blank line is just above:
            # closes the current chunk, has no inline content of its own
            # worth scanning, and resets `prev_was_blockquote` so the
            # NEXT `>` line (if any) starts a fresh chunk too, rather than
            # being treated as continuing whatever paragraph came before.
            #
            # `prev_blockquote_depth` is NOT reset to 0 here, unlike the
            # genuine blank line above -- found auditing this in round 48,
            # and round 47's comment further down asserted the opposite
            # ("bare `>` lines ... genuinely close the quote"), which is
            # what this branch's own docstring already contradicts: a bare
            # `>` closes the PARAGRAPH, the quote itself stays OPEN at this
            # line's own depth. Zeroing it made the very next
            # `> [!type] Title` line look like a fresh callout one level
            # deeper than nothing, so the callout branch below excluded its
            # whole marker+title line from every chunk as an inert,
            # never-inline-parsed title -- while mistune, still inside the
            # same open quote, renders it as an ordinary paragraph with the
            # `[!type]` literal and its `[[link]]`/`#tag` LIVE (measured on
            # `">\n> [!note] Title [[Real Page]] #realtag\n"`: the renderer
            # emits both anchors, the extractors returned nothing at all).
            # Keeping the depth leaves a DEEPER marker (`>\n> > [!note]`,
            # a genuinely new nested block) recognized exactly as before.
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = min(line_end + 1, len(text))
            prev_was_blockquote = False
            prev_blockquote_depth, _rest = _blockquote_nesting_depth_and_rest(line)
            continue

        if table_open:
            # Still inside an already-detected table -- see
            # `_TABLE_PIPE_ROW_RE`'s own (module-level) docstring for the
            # full reasoning. `_is_table_row_shaped()` (not a style-
            # specific check) mirrors mistune's own real continuation
            # behavior directly: confirmed live that an open table
            # genuinely swallows ANY subsequent line containing a `|` as
            # another row, with no special-casing for a line that
            # happens to also look like a blockquote/list/heading marker
            # (`"> not part | of the table\n"` right after an open,
            # top-level table becomes a literal ">"-containing table
            # CELL, not a blockquote, in the real renderer) -- so this
            # check intentionally does NOT re-run any of this loop's
            # OTHER block-boundary logic for a continuing row line.
            if _is_table_row_shaped(line):
                continue
            # This line no longer continues the table -- force a
            # boundary here (mirrors `starts_new_block` below) and let
            # the rest of THIS loop iteration decide what this line
            # actually is (blank, heading, ordinary text, ...) normally.
            table_open = False
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = line_start

        # A CommonMark §4.6 type-1..5 raw HTML block, closer and all --
        # round 49, see `_RAW_HTML_BLOCK_KINDS`/`_raw_html_block_lines()`
        # for the two failures this closes. Excluded from every chunk
        # exactly like a thematic break: its content is raw HTML, never
        # inline markdown, so no `[[Link]]`/`#tag` inside one is ever real.
        # The flags reset to "no quote open" because that is what mistune
        # does -- measured on `"> quote\n<!-- c -->\n> [!note] ... \n"`,
        # where the quote really is closed and the third line really is a
        # fresh callout with an escaped, inert title.
        #
        # UNLIKE `is_html_block_open` (which feeds the flag reset only,
        # deliberately -- see its own comment below), this DOES break the
        # chunk. Round 48's measurement that a boundary makes things worse
        # was about the type-6 block it was scoped to, whose end mistune
        # decides by a blank line and cuts short inside a list or a quote:
        # `_mask_code()` blanks a whole chunk that STARTS with a
        # `_HTML_BLOCK_OPEN_RE` opener, so a boundary there lost rendered
        # tags. These kinds end at an explicit closing marker instead, the
        # excluded span stops exactly there, and `_mask_code()` never sees
        # a chunk starting with one at all.
        #
        # The flags reset only for the kinds mistune's own blockquote break
        # set contains -- see `_BLOCK_HTML_RE`. A `<pre>`/`<script>`/
        # `<style>`/`<textarea>` block is NOT one of them: the quote stays
        # open across it, and zeroing the depth there made the callout
        # branch above swallow a `> [!type] Title` line whose link and tag
        # the renderer draws live.
        #
        # `_excluding_would_strand_an_html_opener()` is the one shape both
        # of these new branches must NOT take -- see there.
        # `_raw_html_block_lines()` has already asked it, once, for the
        # whole block.
        closes_a_quote = raw_html_lines.get(line_index)
        if closes_a_quote is not None:
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = min(line_end + 1, len(text))
            if closes_a_quote:
                prev_was_blockquote = False
                prev_blockquote_depth = 0
            continue

        # A whole `$$...$$` block on ONE line -- round 49, see
        # `_BLOCK_MATH_RE`'s own (module-level) comment. Self-contained
        # opaque math, so it is excluded from every chunk exactly like a
        # thematic break, which is also what puts the boundary mistune
        # really has between it and the paragraph it interrupts.
        #
        # The blockquote flags are deliberately left ALONE, unlike the
        # thematic break's branch: block math is a PLUGIN rule and so is
        # absent from `extract_block_quote()`'s break set (see
        # `_BLOCK_HTML_RE`), which means a `$$...$$` line lazily continues
        # an open quote and renders INSIDE it. Zeroing the depth here made
        # the next `> [!type] Title` line look like a fresh callout and
        # deleted the live link and tag mistune really draws on it.
        single_line_math = _BLOCK_MATH_RE.match(line)
        if (
            single_line_math is not None
            and single_line_math.group("math_text_single") is not None
            and not _excluding_would_strand_an_html_opener(lines, line_index)
        ):
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = min(line_end + 1, len(text))
            continue

        # Setext-heading-underline / thematic-break handling -- round 42,
        # see `_SETEXT_UNDERLINE_RE`/`_THEMATIC_BREAK_RE`'s own (module-
        # level) docstrings for the full reasoning, including why the
        # `not prev_was_blockquote` guard on the setext branch is load-
        # bearing (a bare underline lazily continuing an open blockquote
        # paragraph is NOT a real setext heading, confirmed directly).
        #
        # Checked in this exact order -- setext BEFORE thematic-break --
        # to match mistune's own precedence for the shapes that satisfy
        # both patterns at once (a solid, no-interior-gap run of `-`
        # characters, e.g. plain `"---"`): setext wins whenever a
        # paragraph is genuinely open for it to convert.
        if chunk_start < line_start and not prev_was_blockquote and _SETEXT_UNDERLINE_RE.match(line):
            # Converts the still-open paragraph into a heading; this line
            # is its LAST line -- force a close AFTER it (mirrors the ATX
            # heading handling below), but do NOT reset `chunk_start`:
            # unlike an ATX heading (always its own standalone line), a
            # setext underline is the CONTINUATION/close of the chunk
            # that's already open, not a fresh start of its own.
            close_after_this_line = True
        elif _THEMATIC_BREAK_RE.match(line):
            # Self-contained, no inline content of its own worth scanning
            # -- excluded from every chunk exactly like a blank line.
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = min(line_end + 1, len(text))
            prev_was_blockquote = False
            prev_blockquote_depth = 0
            continue
        elif (
            not _BLOCKQUOTE_RE.match(line)
            and not _LIST_START_RE.match(line)
            and _is_table_row_shaped(line)
            and line_index + 1 < len(lines)
            and _is_table_delimiter_row(lines[line_index + 1])
        ):
            # A genuine GFM table START -- see `_TABLE_PIPE_ROW_RE`'s own
            # (module-level) docstring for the full reasoning. Force-
            # closes whatever was open before it (mirrors
            # `starts_new_block` below for headings/lists), then lets the
            # table's own header/delimiter/row lines extend a FRESH chunk
            # (via `table_open`, checked near the top of this loop) rather
            # than being scanned separately per line -- table cells still
            # get their real content scanned normally this way, matching
            # the "well-formed, self-contained table" case that already
            # worked correctly even before this fix.
            #
            # `not _BLOCKQUOTE_RE.match(line)` -- TOP-LEVEL only, the same
            # documented, deliberate narrower scope
            # `_SETEXT_UNDERLINE_RE`'s own docstring already accepts for
            # setext headings, and for the identical reason: this ALSO
            # doubles as the guard against a false-positive on ordinary
            # blockquote paragraph text that merely happens to contain a
            # `|` (confirmed directly: `"> some text | more text\n"`
            # would otherwise match `_TABLE_NP_ROW_RE`, even though it is
            # NOT a table row at all in the real renderer).
            #
            # `not _LIST_START_RE.match(line)` -- found auditing this in
            # round 43: a table-header-candidate line that ALSO happens to
            # be list-marker-shaped (e.g. "5. Col1 | Col2") is NEVER a
            # top-level table in real mistune, regardless of whether that
            # marker is actually allowed to interrupt an open paragraph
            # (`_list_marker_interrupts_a_paragraph()`'s own concern,
            # checked separately below for `is_list_start`) -- confirmed
            # directly against real mistune output for all four
            # combinations: a bare (no preceding paragraph) OR
            # interrupt-eligible (start value 1) list-shaped table header
            # is parsed as an ORDINARY LIST whose ITEM happens to contain
            # a NESTED table (`<ol><li><table>...`), never as a top-level
            # table -- and a NON-interrupt-eligible one (start value != 1,
            # right after an open paragraph) doesn't even open a list,
            # falling through as ordinary literal paragraph continuation
            # text instead, with NO table forming at all (mistune's
            # `list` block rule wins the rule-priority race purely by
            # PATTERN shape, before any interrupt-eligibility check even
            # runs, and never falls back to trying `table` as an
            # alternative when it declines -- unlike `parse_setex_heading`'s
            # own explicit, hand-coded thematic_break/list fallback,
            # `list`'s own parser has no equivalent "try table instead"
            # escape hatch). Before this fix, this scanner force-closed
            # the current chunk and entered `table_open` mode for EVERY
            # list-shaped table-header candidate unconditionally --
            # wrongly splitting (and, worse, in the non-interrupt-eligible
            # case, wrongly treating as opaque table syntax) content that
            # mistune actually renders as one continuous, ordinary
            # paragraph with a real, live wikilink inside it: confirmed
            # directly that `"open [[before\n5. Col1 | Col2\n---|---\n
            # after]] #tag\n"` renders ONE real `<a class="wikilink...">`
            # spanning the ENTIRE span, no table, no list -- while this
            # scanner used to return three separate chunks for it and
            # `extract_wikilinks()` wrongly reported NO link at all for a
            # genuinely live one (the mirror-image failure mode from the
            # phantom-link bugs this function's other fixes target: a
            # REAL, rendered link silently dropped instead of a fake one
            # fabricated). Falling through here (not `continue`-ing) lets
            # the existing `is_list_start`/`_list_marker_interrupts_a_
            # paragraph()` logic below decide this line's OWN fate
            # correctly, exactly as it already did before table detection
            # existed at all.
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = line_start
            table_open = True
            continue

        # A callout's marker+title line (`> [!type] Title`), at ANY
        # nesting depth -- `>[!type]...` at the top level, `> > [!type]...`
        # nested one level inside another blockquote/callout, and so on --
        # ONLY recognized as such when it's the FIRST line of a FRESH
        # block one level deeper than whatever was already open (verified
        # directly: the identical text appearing as a CONTINUATION line of
        # an already-open quote AT THAT SAME DEPTH is just ordinary
        # paragraph text, no special title/body split at all -- mistune's
        # own block-rule dispatch only ever tries `CALLOUT_MARKER` at the
        # START of a new block, per `callout.py`'s
        # `md.block.register(..., before="block_quote")`). Found auditing
        # this in round 37 (the depth-1 case) and round 39 (generalized to
        # any depth): `callout.py`'s own module docstring documents, as a
        # deliberate "Known simplification", that a callout's title is
        # HTML-escaped as plain text and NEVER run through inline markdown
        # at all (`render_callout()` puts `escape(title)` directly into
        # the output, no mistune inline pass, regardless of nesting depth)
        # -- but this scanner used to have zero awareness of that
        # distinction (depth 1) or only handled depth 1 specifically
        # (round 37's own fix), treating a marker+title line at any OTHER
        # depth exactly like an ordinary blockquote paragraph line. A
        # `[[Page]]`/`#tag` written in a callout's TITLE was then extracted
        # as a genuine, live link/tag even though it's never rendered as
        # one anywhere on the page -- feeding a phantom entry into
        # `PageRead.links`/`get_backlinks()`/`get_link_graph()`'s
        # `page_tags`, with no corresponding clickable content the reader
        # could ever find.
        #
        # Requires TRUE nesting depth (`_blockquote_nesting_depth_and_rest()`,
        # round 39), not just "was the previous line also a blockquote
        # line" -- an earlier version of this fix used a single-level
        # strip + `prev_was_blockquote` check instead, which couldn't tell
        # "this line opens a genuinely NEW block one level deeper" apart
        # from "this line CONTINUES at a depth an earlier line already
        # established" (e.g. `"> > intro\n> > [!note] Title #tag"` -- both
        # lines equally 2 levels deep, so the second is ordinary paragraph
        # continuation text per mistune, not a callout at all) -- and
        # wrongly excluded (hid) a real, live tag/link sitting on that
        # kind of same-depth continuation line.
        #
        # `callout_depth > prev_blockquote_depth` (ANY strict increase),
        # not `== prev_blockquote_depth + 1` (exactly one level deeper) --
        # found auditing this in round 40: round 39's own exact-equality
        # version missed a single line opening MORE than one new
        # blockquote level at once, either as the very first line of a
        # fresh chunk (`"> > [!note] ..."`, establishing 2 levels
        # together -- `prev_blockquote_depth` is 0 there, `callout_depth`
        # is 2, never satisfying `== 0 + 1`) or as a jump from an
        # already-open shallower depth straight to a much deeper one
        # (`"> quote\n> > > [!note] ..."`). Verified directly against
        # mistune's real block parser that BOTH shapes -- and jumps of
        # more than 2 levels -- genuinely open a fresh, real callout
        # (HTML-escaped literal title, no live `<a>`) exactly like the
        # already-correctly-handled single-level-jump case, so the strict
        # inequality is the right generalization, not an over-broadening:
        # `callout_depth > prev_blockquote_depth` is false whenever the
        # depth is unchanged (the same-depth-continuation case round 39's
        # OWN fix was specifically about) and ALSO false when depth
        # DECREASES -- verified separately that a shallower-than-open
        # blockquote marker is a CommonMark "lazy continuation" of the
        # deeper paragraph already in progress, not a fresh block at all
        # (mistune renders it as ordinary literal continuation text
        # inside the still-open deeper blockquote, matching this
        # condition's own "not fresh" answer for that case too).
        #
        # `_CALLOUT_MARKER_LINE_RE.match(">" + callout_rest)` reuses the
        # EXISTING single-`>`-prefixed regex rather than a second, near-
        # duplicate pattern for the marker shape alone: `callout_rest` is
        # what's left after stripping ALL of this line's own leading `>`
        # levels, so prepending exactly one `>` back reconstructs the
        # identical shape that regex already expects.
        #
        # Excluded here entirely (no chunk of its own, like a blank line)
        # -- but `prev_was_blockquote`/`prev_blockquote_depth` are still
        # updated just below, so the callout's own BODY (the following
        # `>`-prefixed lines, one level deeper again) continues to be
        # scanned normally as an ordinary blockquote continuation,
        # matching `render_callout()`'s own behavior: the body genuinely
        # IS run through mistune's normal inline rendering, unlike the
        # title.
        callout_depth, callout_rest = _blockquote_nesting_depth_and_rest(line)
        if callout_depth > prev_blockquote_depth and _CALLOUT_MARKER_LINE_RE.match(">" + callout_rest):
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = min(line_end + 1, len(text))
            prev_was_blockquote = True
            prev_blockquote_depth = callout_depth
            continue

        is_heading = bool(_ATX_HEADING_RE.match(line))
        # `callout_depth > 0`, not a fresh `_BLOCKQUOTE_RE.match(line)`
        # call -- `callout_depth` (just computed above for the callout
        # check) already tells us this for free; a redundant second
        # regex attempt against the same line was exactly the kind of
        # avoidable per-line overhead round 38's own performance fix
        # eliminated elsewhere in this function.
        is_blockquote = callout_depth > 0
        # A list marker only force-closes the current chunk if it's either
        # (a) a shape CommonMark always lets interrupt an open paragraph --
        # a bullet marker, or an ordered marker starting at exactly `1`
        # (see `_list_marker_interrupts_a_paragraph()`'s own docstring for
        # the round-38 finding this fixes), or (b) there's no open
        # paragraph AT ALL for that interrupt-only restriction to matter
        # against (`chunk_start == line_start`: nothing precedes this line
        # in the chunk it would otherwise be force-closing) -- CommonMark
        # lets an ordered list legitimately START at any number when
        # there's nothing to interrupt. Matched once (`list_match`), not
        # twice, regardless of which branch below ends up needing it -- see
        # `_list_marker_interrupts_a_paragraph()`'s own perf note.
        list_match = _LIST_START_RE.match(line)
        is_list_start = list_match is not None and (
            chunk_start == line_start or _list_marker_interrupts_a_paragraph(list_match)
        )
        # `or _blockquote_line_opens_a_nested_block(line)` -- found
        # auditing this in round 35, see that function's own docstring:
        # a repeated `>` line still starts a fresh chunk when its OWN
        # content (after the marker) opens a nested blockquote/list/
        # heading, even though the previous line was also a `>` line.
        # `is_html_block_open` -- found auditing this in round 48. A
        # CommonMark §4.6 type-6 raw HTML opener (`<div>`, `<table>`,
        # `<pre>`, ... -- `_HTML_BLOCK_OPEN_RE`, whose tag list comes from
        # mistune's own `BLOCK_TAGS`/`PRE_TAGS`) INTERRUPTS an open
        # paragraph, so it is NOT the lazy continuation round 47's guard
        # below assumed every non-blank, non-`>`, non-block-start line to
        # be: the quote's paragraph really does end there. Round 47 stopped
        # resetting the two flags on such a line, so the `>` line AFTER an
        # opener no longer force-started a fresh chunk and one chunk then
        # spanned a boundary the renderer really has -- measured on
        # `"> t ` k\n> q #a1 [[Real Page]]\n<div>\n> t ` k\n"`, the
        # backticks paired across it and `_mask_code_spans()` blanked a
        # link and a tag the page renders live. That is the deletion
        # direction this module's masking rules exist to avoid, not the
        # phantom one.
        #
        # It feeds the flag reset ONLY, deliberately not `starts_new_block`.
        # Making the opener start a chunk of its own is what CommonMark
        # says, and it is measurably WORSE here: `_mask_code()` blanks a
        # whole chunk that STARTS with an opener, and that branch's own
        # "chunk boundaries are at least as fine as the blank line that
        # ends a type-6 block, so the worst this can do is mask too LITTLE"
        # argument does not hold inside a list or a quote, where mistune
        # ends the HTML block early. Tried: seven new shapes lost a
        # rendered tag outright, e.g. `"1. one\n</div>\n5. five\n#tg1\n"`,
        # whose `#tg1` mistune renders as a live tag in the next list item.
        # So the two cases this does not reach stay as they were, both of
        # them older than round 47 and neither a regression: a top-level
        # `"p [[Real Page]]\n<div>\np"` (no quote flag to reset) and
        # `"> q\n> <div>\n> p"` (the opener nested at the same depth).
        is_html_block_open = bool(_HTML_BLOCK_OPEN_RE.match(callout_rest))
        # Snapshotted here because the flag reset further down overwrites it
        # with THIS line's answer, and the raw-HTML-block check at the very
        # end of the loop needs the state ABOVE this line -- see there.
        quote_open_above = prev_was_blockquote
        # A whole-line `![[...]]` -- round 50. Since round 47 this is a real
        # mistune BLOCK rule (`EMBED_BLOCK_PATTERN`, registered
        # `before="table"`), so it interrupts an open paragraph and ends the
        # one before it, and nothing here knew: `"%%\n![[Note]]\n%%\n"`
        # was one chunk, the two `%%` paired inside it, and `_scan_real_content()`
        # scanned a real, rendered embed as hidden comment text while the
        # renderer showed the embed and two literal `%%` lines.
        #
        # The pattern is column-0..3 with nothing else on the line, so a
        # quoted or listed `![[...]]` never matches -- which is exactly
        # right, and measured: inside an open quote or list item the rule
        # does not fire at all and the embed renders INLINE, one paragraph
        # with the text around it. `_nothing_is_open_above()` is that same
        # rule for the LAZY-CONTINUATION case the line shape cannot see,
        # and column 0 (not the pattern's own 0..3) for the indented one it
        # cannot tell from list content -- see there for both. Like an ATX
        # heading, this does NOT close an open blockquote (`wikiembed_block`
        # is absent from `extract_block_quote`'s break set), which is why it
        # is excluded from the flag reset below in the same breath
        # `is_heading` is.
        is_embed_block = (
            not line.startswith(" ")
            and _EMBED_BLOCK_LINE_RE.match(line) is not None
            and _nothing_is_open_above(lines, line_index)
        )
        starts_new_block = (
            is_heading
            or is_list_start
            or is_embed_block
            or (is_blockquote and (not prev_was_blockquote or _blockquote_line_opens_a_nested_block(line)))
        )
        # Both assignments are guarded by `is_blockquote or starts_new_block`
        # -- found auditing this in round 47. A non-blank line that is
        # neither a blockquote line nor a block start of its own is a
        # CommonMark LAZY CONTINUATION: the blockquote above it is still
        # OPEN, and mistune keeps appending to the same paragraph inside
        # it. Resetting the two flags to "no quote open" there made the
        # NEXT `> [!type] ...` line look like a fresh callout one level
        # deeper than nothing, so the callout branch above excluded its
        # whole marker+title line from every chunk -- while mistune, still
        # inside the open quote, renders that line as ordinary paragraph
        # text with the `[!type]` literal and its `[[link]]`/`#tag` LIVE.
        # A real, clickable link and a real tag disappeared from
        # `PageRead.links`, `get_backlinks()` and the graph. Leaving the
        # flags alone also stops the same line force-starting a fresh
        # chunk, which matches the one merged paragraph mistune produces.
        # A blank line still resets both (above): it genuinely closes the
        # quote, a lazy continuation does not. A bare `>` line resets only
        # `prev_was_blockquote` and KEEPS the depth -- this sentence said
        # it reset both, on the ground that it too "genuinely closes the
        # quote", and round 48 measured that it does not: see that
        # branch's own comment for the link and tag the claim cost.
        #
        # `callout_depth` alone, not a conditional -- it's already exactly
        # 0 whenever `is_blockquote` is False (`is_blockquote` IS
        # `callout_depth > 0`, computed together just above).
        #
        # `list_match is not None`, not `is_list_start`, and `and not
        # (is_heading and not is_blockquote)` -- found auditing this in
        # round 49, and they are the third and fourth instance of the ONE
        # bug this pair of flags keeps having: the reset condition is a
        # list of lines that START A BLOCK, and what these two flags
        # actually have to answer is which lines CLOSE AN OPEN
        # BLOCKQUOTE in mistune. The two are not the same set, in both
        # directions.
        #
        # A top-level ATX heading starts a block and does NOT close the
        # quote: mistune parses `"> quote\n## H2\n"` as a heading INSIDE
        # the still-open blockquote, so a following `> [!type] Title` line
        # is ordinary paragraph text at the SAME depth with its
        # `[[link]]`/`#tag` LIVE. Zeroing the depth made the callout branch
        # above exclude that whole line from every chunk as an inert,
        # never-inline-parsed title (measured on
        # `"> quote\n## H2\n> [!note] Title [[Delta]] #tfive\n"`: the
        # renderer emits both anchors, the extractors returned nothing) --
        # the same DELETION the round-47 lazy-continuation fix and the
        # round-48 bare-`>` fix were each made for.
        #
        # An ordered list marker whose start value is not `1` is the mirror
        # image: `is_list_start` deliberately refuses it after an open
        # paragraph (`_list_marker_interrupts_a_paragraph()`, round 38),
        # but mistune closes the QUOTE at it anyway -- `"> quote\n5. item\n"`
        # really does emit `<ol start="5">` and end the blockquote. Leaving
        # the depth at 1 kept the callout branch from firing on the next
        # `> [!note] Title` line, so a title mistune escapes verbatim
        # reported a link and a tag no reader can click -- the phantom
        # direction, the milder half of the same mismatch. The marker still
        # does not force a chunk boundary (`starts_new_block` is unchanged):
        # that restriction is about interrupting a PARAGRAPH, which is a
        # different question from closing a quote.
        if (is_blockquote or starts_new_block or is_html_block_open or list_match is not None) and not (
            (is_heading or is_embed_block) and not is_blockquote
        ):
            prev_was_blockquote = is_blockquote
            prev_blockquote_depth = callout_depth
        if starts_new_block:
            if chunk_start < line_start:
                chunks.append((chunk_start, line_start))
            chunk_start = line_start
        # `or (is_blockquote and _blockquote_line_is_nested_heading(line))`
        # -- found auditing this in round 37, see that function's own
        # docstring: a heading is ALWAYS exactly one line in CommonMark,
        # regardless of blockquote nesting depth -- the STARTING half of
        # that rule was already implemented (via
        # `_blockquote_line_opens_a_nested_block()`, just above), but
        # nothing forced the chunk to CLOSE again right after a
        # heading nested inside a quote, the way it already does for a
        # top-level one.
        # `or is_embed_block` -- round 50, and for the identical reason: a
        # whole-line `![[...]]` is a block of exactly one line, so the chunk
        # has to close again after it as well as start at it. Starting only
        # would leave the `%%` on the line AFTER the embed inside the
        # embed's own chunk, pairing it with a `%%` further down.
        if is_heading or is_embed_block or (is_blockquote and _blockquote_line_is_nested_heading(line)):
            close_after_this_line = True

        # Enters math-block mode starting with the NEXT line -- checked
        # last, after this line's OWN chunk membership is already decided
        # above: the opening `$$` line itself is ordinary, un-special
        # paragraph-shaped text (matches none of the checks above), so it
        # naturally joins whatever chunk it would have anyway. Only
        # top-level `$$` block math is handled here -- `math_in_quote`/
        # `math_in_list` (render.py's `build_markdown()`) also enable a
        # `$$` block to open one level inside a blockquote/list, but
        # `_MATH_BLOCK_OPEN_RE` requires column 0-3, not a `>`/list-marker
        # prefix, so a quoted/listed `$$` opener isn't matched here --
        # narrower than full fidelity, in the same accepted spirit as this
        # function's other documented gaps (no fenced-code-block
        # awareness, no thematic-break handling): a real but rare shape,
        # left for a future round rather than compounding this fix's own
        # scope.
        # `and has_closer_at_or_after[line_index + 1]` -- found auditing
        # this in round 41 (see `has_closer_at_or_after`'s own comment,
        # above the main loop, for the full reasoning): only enter math-
        # block mode when a real closer genuinely exists somewhere later
        # in the document. `line_index + 1`, not `line_index`, since
        # mistune's own multi-line closer must be on a DIFFERENT, later
        # line than the opener -- checking from strictly after the
        # opener's own line matches that (a bare `_MATH_BLOCK_OPEN_RE`
        # line never simultaneously satisfies `_MATH_BLOCK_CLOSE_RE`'s
        # own, more restrictive column-0-only shape anyway, but this is
        # the deliberate, explicit reason rather than an accident of the
        # two patterns happening not to overlap). `has_closer_at_or_after`
        # is sized `len(lines) + 1` specifically so `line_index + 1` is
        # always a valid index, including when the opener is the very
        # last line (`has_closer_at_or_after[len(lines)]` is the fixed
        # sentinel `False` -- correctly "no closer" for an opener with no
        # lines after it at all). When no closer exists, this line is
        # simply left alone here -- it already finished its OWN ordinary
        # chunk-membership decision above (matches none of the heading/
        # list/blockquote checks, so it just joins whatever chunk it
        # would have anyway), and normal per-line processing resumes
        # immediately on the next line, matching mistune's real fallback.
        if _MATH_BLOCK_OPEN_RE.match(line) and has_closer_at_or_after[line_index + 1]:
            math_block_open = True

        # Asked LAST, of a line whose own chunk membership is now settled,
        # and only when this line is its chunk's FIRST -- exactly the
        # condition `_mask_chunk()` blanks on, which is what keeps the two
        # reading the same block. See `html_block_depth` above.
        # `is_html_block_open` and `callout_depth`/`callout_rest`, not a
        # second `_blockquote_nesting_depth_and_rest()` and a second
        # `_HTML_BLOCK_OPEN_RE` match: all three are this same line's,
        # computed unconditionally above and unchanged since, and this loop
        # runs once per line of every page scanned per request.
        #
        # `_opens_a_block()` as well as the chunk head, and it is load-
        # bearing: a chunk can START at a line mistune has a container open
        # at, where the raw-HTML block ends EARLY rather than at the blank
        # line. Measured on `"1. >q\n$$x$$\n<br>\n\t- tabbed\n# H\n$$x$$\n"
        # "See [[Alpha]] and #realtag\n<!--\n"`, where the excluded `$$x$$`
        # line starts a chunk at the `<br>` while mistune is still inside
        # the quote: suppressing every later boundary handed `_mask_chunk()`
        # one chunk running to end of document and deleted a live link and
        # tag. Requiring a provable block start above the opener leaves
        # those lines exactly as they were, the phantom direction.
        # `not quote_open_above` is the second half of the same guard:
        # `_opens_a_block()` reads one line back, and an ATX heading nested
        # in a still-open quote satisfies it while the quote is what
        # actually decides where the block ends. Measured on
        # `"``\n# H\n> quote\n# H\n<details>\n- item\n[^1]: #tag\nsee[^1]\n"`,
        # whose `#tag` mistune renders live in the list item after the
        # quote closes.
        if (
            chunk_start == line_start
            and not quote_open_above
            and _opens_a_block(text, line_start)
            and (is_html_block_open or _HTML_TYPE7_OPEN_RE.match(callout_rest))
        ):
            html_block_depth = callout_depth

    if chunk_start < len(text):
        chunks.append((chunk_start, len(text)))
    return chunks


def block_start_at(text: str, offset: int) -> int:
    """Where the approximate CommonMark BLOCK containing `offset` begins,
    or `offset` itself when no block contains it (a blank line, a thematic
    break, a callout's own marker+title line -- every line
    `_split_into_scan_chunks()` deliberately excludes from every chunk).

    Public (no leading underscore) as of round 48, for the same reason
    `mask_fenced_blocks()` above is: `render._extract_block()` has to agree
    with this module about where a block begins, and it did not. It walked
    back to the nearest blank line and then stepped over a LEADING run of
    ATX headings, on the stated ground that a heading is "the one block
    that routinely abuts a paragraph with no blank line between them" --
    measured, at least five do, and each one was transcluded along with the
    paragraph that carries the `^block-id`: an interrupting ATX heading, a
    setext heading, a GFM table, a thematic break, and (round 49) a
    CommonMark §4.6 type-1..5 raw HTML block, which opens and closes on its
    own line. That fifth one is the reason this list is an "at least":
    round 48 wrote it as four and the set was already bigger. blockref.py
    hangs the id on ONE `<p>`, so everything else in that fragment carries
    no id at all, and with a setext title the host document also inherited
    the source page's `<h1>`. The block signals this splitter already
    computes are the same ones that question needs, so asking it is what
    stops the two drifting rather than a line shape hand-copied into
    render.py -- which is also why the fifth shape needed no change there
    at all.

    Round 52 gave that caller the END too, so it now asks `block_span_at()`
    below and this is the start half of that one answer -- the same
    question, kept under the name docs/AUDIT-ROUND-47.md records it by.
    """
    return block_span_at(text, offset)[0]


def block_span_at(text: str, offset: int) -> tuple[int, int]:
    """`block_start_at()`'s answer and the block's END, as one span --
    `(offset, offset)` when no block contains `offset`, for the same reason
    that function returns `offset` there.

    The END half is round 52. `render._extract_block()` asked only where a
    block BEGAN and then took any line whose tail is a `^block-id` marker,
    while blockref.py assigns an id only when the marker run reaches the end
    of the whole rstripped PARAGRAPH (`_strip_block_id`: `if end ==
    len(stripped)`). So the two halves disagreed about what a block
    reference IS, and the disagreement was silent: a marker ending a
    NON-FINAL line of a hard-wrapped paragraph is literal text on the source
    page with no id anywhere, and `![[Note#^blk]]` transcluded everything
    from the block's start UP TO that marker -- a truncated sentence
    presented as the whole quoted block, with no notice, which is the exact
    defect round 47 fixed from the other end. Knowing where the block ends
    is what lets that side ask blockref's own question.
    """
    for start, end in _split_into_scan_chunks(text):
        if start <= offset < end:
            return start, end
        if start > offset:
            break
    return offset, offset


# Mirrors mistune's own `mistune.plugins.footnotes.REF_FOOTNOTE`/
# `_FOOTNOTE_LABEL` patterns EXACTLY (not imported directly -- like
# `block_parser.py`'s SPECIFICATION dict and `mistune.plugins.table`'s
# constants elsewhere in this module, these are plain module-level names
# inside a plugin file, not a name this project's own dependency on
# mistune treats as stable/public). `re.MULTILINE` -- mistune's own block
# rules are ALL compiled with this flag (`Parser.sc_flag = re.M`,
# `mistune/core.py`), so `^` here means "start of a LINE", not "start of
# the whole string", matching mistune's real semantics exactly.
#
# Found auditing this in round 44: a footnote-definition line (`[^1]:
# ...`, GFM-plugin syntax this app's own render.py already enables via
# `_GFM_PLUGINS` -- live, in-use functionality, not hypothetical) ALWAYS
# interrupts an open paragraph with no blank line needed (mistune's
# `ref_footnote` block rule has no "last_token must be X" interrupt gate
# the way `setex_heading` does -- it's tried unconditionally, like
# `table`), and -- critically -- mistune's own `BlockState.add_paragraph()`
# (mistune/core.py) SPLICES the footnote-definition line's own text back
# OUT entirely: `parse_ref_footnote()` never appends any token to
# `state.tokens` at all (only stashes the definition text into
# `state.env['ref_footnotes']`, consumed later, after the WHOLE document,
# by the separate `footnotes` section at the bottom of the page) -- so
# when `add_paragraph()` is next called for the text AFTER the footnote
# line, it appends onto the SAME, still-open paragraph token from BEFORE
# it (its own logic: extend the last token if it's already a paragraph,
# don't start fresh), re-merging the paragraph text on either side into
# ONE CONTIGUOUS inline-parsed span with the footnote line's own raw
# characters entirely absent from it. Confirmed directly:
# `mistune.create_markdown(plugins=['footnotes'])('para1\\n[^1]: def\\n
# para2\\n')` renders `'&lt;p&gt;para1\\npara2&lt;/p&gt;\\n'` -- ONE paragraph,
# the footnote-definition line vanished without a trace, not two
# separate paragraphs the way an ordinary interrupting construct
# (heading/list/etc) would produce.
#
# Confirmed this is a genuinely SEPARATE problem from
# `_split_into_scan_chunks()`'s own block-boundary job (that function
# needed NO changes for this fix -- verified directly that a bare
# `[^1]: ...` line, starting with `[`, doesn't match ANY of its existing
# boundary patterns, so it was ALREADY correctly staying inside whatever
# chunk was open, exactly matching mistune's real one-paragraph
# structure): the bug isn't a wrongly-SPLIT chunk, it's that the
# footnote-definition line's own raw characters -- still physically
# present WITHIN the correctly-unsplit chunk's own `(start, end)` span --
# contain a literal `[` (the `[^1]:` marker itself), which `_WIKILINK_RE`'s
# `target` character class deliberately EXCLUDES (the round-13 ReDoS
# fix's own comment, above `_WIKILINK_RE`'s definition) -- breaking a
# real, multi-line wikilink match that spans across it even though
# mistune's real, spliced-and-remerged text has no such break in it at
# all. Confirmed: `render_page_html('See [[Target Page\\n[^1]: a
# footnote\\nName]] for more.\\n', [])` renders a genuine, live
# `&lt;a class="wikilink"&gt;` (mistune never even SEES the footnote line as
# part of the link's own inline-parsed text -- it's gone by the time
# inline parsing runs), while `extract_wikilinks()` on the identical text
# returned nothing at all before this fix.
_FOOTNOTE_LABEL = r"(?:[^\\\[\]\s]|\\.){1,500}"
_REF_FOOTNOTE_RE = re.compile(
    r"^(?P<footnote_lead> {0,4})"
    r"\[\^(?P<footnote_key>" + _FOOTNOTE_LABEL + r")]:[ \t\n]"
    r"(?P<footnote_text>[^\n]*(?:\n+|$)"
    r"(?:(?P=footnote_lead) {1,4}(?! )[^\n]*\n+)*"
    r")",
    re.MULTILINE,
)

#: An INLINE footnote REFERENCE (`[^1]`), mirroring mistune's own
#: `INLINE_FOOTNOTE` exactly, the same way `_REF_FOOTNOTE_RE` above mirrors
#: `REF_FOOTNOTE` and for the same reason -- round 49. It shares
#: `_FOOTNOTE_LABEL` with it, so the two can only ever agree about what a
#: key is.
_INLINE_FOOTNOTE_RE = re.compile(r"\[\^(?P<footnote_key>" + _FOOTNOTE_LABEL + r")\]")


#: A fenced code block's OPENING line, after any blockquote markers have
#: been stripped: 3+ backticks or tildes indented at most 3 spaces.
#:
#: A fence opened on a LIST-ITEM MARKER line is deliberately NOT handled
#: here -- see `_LIST_FENCE_RE` below for why it needs the stricter,
#: closer-required treatment instead of this scanner's run-to-EOF one.
#:
#: For a BACKTICK fence the info string may not itself contain a backtick
#: (CommonMark §4.5) -- without that, ```` ```x``` ```` alone on a line, an
#: ordinary inline code span, would be misread as a fence opener and blank
#: everything after it.
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(?:(?P<btick>`{3,})[^`\n]*|(?P<tilde>~{3,})[^\n]*)$")

#: A fenced code block opened on a LIST-ITEM MARKER line (```` - ```py ````,
#: ```` 1. ```py ````) -- round 45. `_FENCE_OPEN_RE`'s `^ {0,3}` anchor
#: never saw one, and the line scanner then matched the block's own CLOSING
#: fence as if it were an opener, leaving the code between them scannable
#: and a ``[[Link]]``/``#tag`` inside it a phantom edge in the graph.
#:
#: Matched as a WHOLE, closer required, rather than being folded into the
#: line scanner: where a list-opened fence actually ENDS in mistune turns
#: out not to follow one simple rule (a column-0 line lazily continues it,
#: a blank line ends it, a thematic break ends the list and it with it),
#: and every attempt to model that in the scanner's run-to-EOF style
#: traded this phantom for the strictly worse DROP -- masking real links
#: that follow. Requiring an explicit closer, and an indented body, keeps
#: the failure on the safe side: an unclosed or dedented list fence simply
#: goes unmasked. This sentence ended "exactly as it did before this
#: pattern existed", which was the part that was wrong -- the line scanner
#: does not simply ignore a block this pattern declines, it walks into its
#: BODY. `_LIST_FENCE_OPEN_RE` below is what makes the promise true.
_LIST_FENCE_RE = re.compile(
    r"(?m)^ {0,3}(?:[-*+]|\d{1,9}[.)])[ \t]+(?P<fence>`{3,}|~{3,})[^\n]*"
    r"(?:\n(?:[ \t][^\n]*)?)*?"
    r"\n[ \t]{1,9}(?P=fence)`*~*[ \t]*$",
)

#: Just the OPENING line of `_LIST_FENCE_RE`'s shape, closer not required
#: -- round 49. `mask_fenced_blocks()`'s line scanner needs to RECOGNIZE
#: such an opener even in the case `_LIST_FENCE_RE` declines to mask, or it
#: walks straight into the block's own BODY and reads the first body line
#: that looks like a fence opener as a fresh TOP-LEVEL one: ordinary
#: two-space list-item indentation is well within `_FENCE_OPEN_RE`'s
#: `^ {0,3}` allowance. Nothing then closes that phantom fence, so every
#: remaining line of the page was blanked -- measured on
#: `"Notes:\n\n- ```\n  ~~~\n\n## Later\n\nSee [[Alpha]] #tone\n"`, which
#: renders a live wikilink and a live tag and whose extractors returned
#: nothing at all. That is the DELETION direction, and `_LIST_FENCE_RE`'s
#: own docstring above promises the opposite ("an unclosed or dedented list
#: fence simply goes unmasked"); this is what makes that sentence true.
_LIST_FENCE_OPEN_RE = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])[ \t]+(?P<fence>`{3,}|~{3,})")

#: A fenced code block's CLOSING line: the same character, at least as long
#: as the opener, and nothing else on the line, indented at most three
#: SPACES -- the same anchor `_FENCE_OPEN_RE` above already uses.
#:
#: `^ {0,3}`, not `^[ \t]*` -- found auditing this in round 47. mistune
#: builds its own closer as `^ {0,3}<char>{len,}[ \t]*(?:\n|$)`
#: (`BlockParser.parse_fenced_code`), i.e. CommonMark §4.5: a backtick/
#: tilde run indented four or more spaces, or by a tab, is code CONTENT,
#: not a closer. Accepting one ended the mask early on a fence mistune
#: keeps open to end of document -- so a nested-fence example (exactly the
#: "page documenting this wiki's own syntax" case `_mask_code` exists for)
#: had everything after the fake closer scanned as live markdown, and its
#: `[[Link]]`/`#tag` became a phantom edge in the graph.
#:
#: Round 53 stopped an unclosed fence claiming the rest of the file at
#: all, so what this anchor still protects is the CLOSED case, and the
#: consequence moved rather than went away: accept a four-space run as a
#: closer and the REAL closer below it reads as a fresh opener, whose
#: body -- everything between the two -- is scanned live.
#: `test_an_over_indented_line_does_not_close_a_fence` had to be given
#: exactly that shape to keep discriminating.
_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(?P<fence>`{3,}|~{3,})[ \t]*$")


def mask_fenced_blocks(text: str) -> str:  # noqa: C901 -- round-51 raw-HTML-block and list-continuation-fence branches
    """Blanks every fenced code block, same length, blockquote- and
    list-aware -- round 45, replacing two regexes that between them got
    three contexts wrong.

    Public (no leading underscore) as of round 47, for the same reason
    `WIKILINK_TEXT_*` and `COMBINING_MARK_CHAR_CLASS_RANGES` are:
    `render._extract_section()` has to agree with this module about which
    lines are inside a fence, and it did not -- it read a `#` line inside
    a ```` ``` ```` block as a real heading and cut a transclusion short
    there, emitting the UNCLOSED opening fence into the host page. Getting
    fence rules right needs the blockquote/list awareness below, so a
    second hand-rolled copy in render.py is exactly the drift this module
    keeps being made public to prevent.

    A single `(?m)^ {0,3}...` pattern cannot see a fence that is nested
    inside anything, and this module needs all three nestings because a
    ``[[Link]]``/``#tag`` written inside ANY of them renders as literal
    code while an unmasked scan counts it as real -- the phantom-edge
    failure `_mask_code` exists to prevent:

    - inside a BLOCKQUOTE or callout, at any nesting depth. Single-level
      `> ``` ` used to be covered only by ACCIDENT -- the inline
      code-span pass, scanning the whole document at once, happened to
      pair the two fence lines as one giant span. Confining that pass to
      one block (see `_mask_code`) is required to stop it deleting real
      links, and removed the accident with it, so the coverage has to be
      real here instead.

    Blanking preserves each line's blockquote prefix rather than wiping
    the whole line: `>` markers are what every downstream block-shape
    check in this module reads, and the masked copy is indexed by offsets
    computed against the real text.

    An unclosed fence runs to end of document at the TOP LEVEL, which is
    what CommonMark says and what mistune does -- but only when the opener
    really was top level, and that premise is the one this scanner cannot
    check. Every audit of this function since round 45 has found another
    way it decides "fence opener" about a line mistune does not, and this
    scanner has no way to know when the last one has been found. Since
    round 56 it therefore does NOT run an unclosed fence to end of
    document: one still open when the loop ends keeps only its delimiter
    runs blanked and its body is put back. See the rollback at the end of
    this function, which is also where the trade that buys is written
    down.

    Inside a list item an unclosed fence does not reach EOF even in mistune,
    and round 51 measured the difference: mistune ends the block with
    the ITEM, so `"- Example:\\n  ```md\\n  sample\\n\\nSee [[Alpha]] and #realtag\\n"`
    renders that last line as a paragraph with a live wikilink and a live
    tag while this scanner -- which matched the continuation-line fence
    with `_FENCE_OPEN_RE`'s own `^ {0,3}` anchor and then never cleared
    `fence_char` -- blanked every remaining line of the document out of
    both extractors, `retarget_wikilinks()` and `render._extract_section()`
    at once. `fence_indent` is that bound: a fence opened on a line
    INDENTED inside an open list item also ends at the first non-blank line
    indented LESS than the opener, which is where the item's own content
    ends. Ending there rather than at EOF is the direction this module
    always takes -- masking less, leaving a phantom rather than deleting a
    rendered link.

    List-opened fences -- a fence on the item's own MARKER line -- are
    handled separately and more conservatively still; see `_LIST_FENCE_RE`.
    """
    out: list[str] = []
    fence_char: str | None = None
    #: The line index of the opener that set `fence_char`, for the rollback
    #: at the end of this function. Reassigned at every opener, so when the
    #: loop ends with a fence still open this is the opener that never
    #: closed. One `int` is the whole state the rollback needs: the three
    #: places that clear `fence_char` do not have to be touched, because
    #: any of them means a LATER opener is the one still open.
    fence_open = 0
    fence_len = 0
    fence_depth = 0
    #: The space indent of an open fence that sits INSIDE a list item, or 0
    #: for one that does not -- round 51, see the docstring above. 0 can
    #: never bite (no line is indented less than nothing), which is exactly
    #: what keeps a top-level fence running to end of document.
    fence_indent = 0
    # Whether a LIST ITEM is still open at this line, and at which
    # blockquote depth -- round 51, asked only of an indented fence opener
    # below. A list is closed by dropping out of its quote, or by a blank
    # line followed by a column-0 line that is not itself a marker; a blank
    # line ALONE does not close one (that is the loose list). Erring open
    # only widens which fences get the dedent bound, which is the masking-
    # less direction.
    list_open_depth: int | None = None
    list_open_blank = False
    # The blockquote depth of an UNMASKED list-opened fence whose body we
    # are still walking through, or `None` -- round 49, see
    # `_LIST_FENCE_OPEN_RE`. Everything from such an opener to the end of
    # its indented body is left alone, which is exactly what
    # `_LIST_FENCE_RE`'s docstring already promised; the state exists only
    # so the scanner does not mistake a body line for a top-level opener
    # and blank the rest of the document.
    list_fence_depth: int | None = None
    list_fence_run = ""
    list_fence_blank = False
    # The blockquote depth of an open CommonMark raw HTML BLOCK, or `None`
    # -- round 51. Inside one a ``` line is raw HTML, not a fence opener:
    # mistune never runs its fence rule there, and this scanner claiming it
    # anyway left an UNCLOSED fence that blanked the rest of the document
    # out of both extractors. Measured on
    # `"<details>\n```\n</details>\n\nSee [[Alpha]] and #realtag\n"`, whose
    # last line renders a live wikilink and a live tag and whose extractors
    # returned nothing at all; same for `<div>`, `<pre>` and `<br>`, and the
    # blast radius is the rest of the FILE, not the block. This is only the
    # ORDER of `_mask_code()`'s two passes made visible -- the chunk pass
    # identifies the same block correctly a moment later, by which time the
    # blanking has happened and cannot be undone.
    #
    # Believed only at a BLOCK START (the document's start or after a blank
    # line), because a type-7 opener may not interrupt a paragraph, and only
    # when the block does not also CLOSE on its own line -- `<pre>x</pre>`
    # is a whole block, and swallowing the fence that follows it would trade
    # this deletion for a phantom. Ends at the next blank line: that is
    # type 6's and type 7's real terminator, and for the types that end at a
    # closing marker instead it ends LATE, which masks LESS rather than more.
    html_block_depth: int | None = None
    fence_anywhere = "```" in text or "~~~" in text
    lines = text.split("\n")
    for line_index, line in enumerate(lines):
        depth, rest = _blockquote_nesting_depth_and_rest(line)
        prefix = line[: len(line) - len(rest)]
        if fence_char is not None:
            # Dropping OUT of the blockquote ends the fence with it, and
            # the line that did so is ordinary content again -- checked
            # against the real renderer, which is the oracle this has to
            # agree with: ``> ``` `` / ``> code`` / ``plain [[T]]`` really
            # does render that last line as a paragraph carrying a link.
            #
            # Clearing the state and FALLING THROUGH (rather than consuming
            # the line here) is deliberate: the line that closed the
            # container can itself be the next fence's opener, and
            # returning early would leave the following block unmasked.
            if depth < fence_depth:
                fence_char = None
            else:
                closer = _FENCE_CLOSE_RE.match(rest) if depth == fence_depth else None
                closes = (
                    closer is not None and closer.group("fence")[0] == fence_char and len(closer["fence"]) >= fence_len
                )
                # The CLOSER is asked first, because its own `^ {0,3}` anchor
                # legitimately admits a line indented LESS than the opener:
                # `"  - nested\n  ```\n```\n"` closes on that column-0 fence
                # in mistune, and letting the dedent below claim it instead
                # turned the closer into a fresh opener that ran to end of
                # document.
                if not closes and fence_indent and rest.strip() and len(rest) - len(rest.lstrip(" ")) < fence_indent:
                    # Dedenting out of the list item ends the fence with the
                    # item, and -- exactly like the blockquote case above --
                    # this line is ordinary content again, so the state is
                    # cleared and the line FALLS THROUGH to be read normally.
                    fence_char = None
                else:
                    out.append(prefix + " " * len(rest))
                    if closes:
                        fence_char = None
                    continue
        if html_block_depth is not None:
            if depth == html_block_depth and rest.strip():
                out.append(line)
                continue
            html_block_depth = None
        if list_fence_depth is not None:
            closer = _FENCE_CLOSE_RE.match(rest) if depth == list_fence_depth else None
            if (
                closer is not None
                and closer["fence"][0] == list_fence_run[0]
                and len(closer["fence"]) >= len(list_fence_run)
            ):
                # An explicit closer of the SAME run ends the suppression,
                # and this one line is blanked even though the block it
                # closes is not: leaving both delimiter runs visible lets
                # `_mask_code_spans()` pair them and blank everything
                # between, which is the very deletion this suppression
                # exists to prevent (measured on `"- ```\n"
                # "5. item [[Zeta]] #tf\nprose [[Alpha]] #ta\n```\n"`).
                list_fence_depth = None
                out.append(prefix + " " * len(rest))
                continue
            # Where a list-opened fence ENDS follows no one simple rule --
            # `_LIST_FENCE_RE`'s docstring is where that is recorded, and it
            # is why that pattern demands an explicit closer instead of
            # modelling it. This suppression does not need the rule, only a
            # bound that cannot end EARLY: a column-0 line lazily CONTINUES
            # such a fence (measured: `"- ```\n  ~~~\n<pre>y</pre>\n  ~~~\n"
            # "## Head [[Delta]] #td\n"` renders that heading's link and tag
            # live), so only a BLANK line followed by a dedent ends it here
            # -- the one shape that ends it in every model. Ending late
            # only leaves a later fence unmasked, which is the phantom
            # direction; ending early is what blanks the rest of the page.
            if depth != list_fence_depth or (list_fence_blank and rest[:1] not in {"", " ", "\t"}):
                list_fence_depth = None
            else:
                list_fence_blank = list_fence_blank or not rest.strip()
                out.append(line)
                continue
        # Tracked only for a document that could contain a fence at all --
        # the state's one consumer is the INDENTED fence opener below, and
        # this loop runs over every line of every page scanned per request.
        if fence_anywhere:
            if list_open_depth is not None and (
                depth != list_open_depth or (list_open_blank and rest[:1] not in {"", " ", "\t"})
            ):
                list_open_depth, list_open_blank = None, False
            if _LIST_START_RE.match(rest):
                list_open_depth, list_open_blank = depth, False
            elif list_open_depth is not None and not rest.strip():
                list_open_blank = True
        if (
            (line_index == 0 or not lines[line_index - 1].strip())
            and (_HTML_BLOCK_OPEN_RE.match(rest) or _HTML_TYPE7_OPEN_RE.match(rest))
            and _explicitly_closed_raw_html_end(rest + "\n") is None
        ):
            html_block_depth = depth
            out.append(line)
            continue
        list_fence_open = _LIST_FENCE_OPEN_RE.match(rest)
        if list_fence_open is not None:
            list_fence_depth, list_fence_run, list_fence_blank = depth, list_fence_open["fence"], False
            out.append(line)
            continue
        m = _FENCE_OPEN_RE.match(rest)
        if m is None:
            out.append(line)
            continue
        run = m.group("btick") or m.group("tilde")
        fence_char, fence_len, fence_depth = run[0], len(run), depth
        fence_open = line_index
        indent = len(rest) - len(rest.lstrip(" "))
        fence_indent = indent if list_open_depth == depth else 0
        out.append(prefix + " " * len(rest))
    if fence_char is not None:
        # An unclosed fence is NOT entitled to the rest of the FILE.
        #
        # CommonMark really does run one to end of document -- at the top
        # level, where mistune agrees. The premise this scanner cannot
        # check is that the opener was top level: rounds 49 and 51 each
        # closed one way of inventing an opener out of something that was
        # not one (a list item's body, a raw HTML block), and round 56
        # fuzzed 120,000 documents against the real renderer and found
        # three more -- a list-opened fence whose own closer leaves an odd
        # third run behind, a closer `_LIST_FENCE_RE.sub()` had already
        # blanked before this scanner ran, and a type-6 HTML opener that
        # interrupted a paragraph, so the block start test above did not
        # believe it. There is no reason to think that list is complete,
        # and the cost of being wrong is not proportionate to the mistake:
        # ONE misread line silently deletes every link and tag below it
        # for the rest of the page.
        #
        # So the body goes back and the failure moves to the other side.
        # Measured on the same 120,000: documents losing a link or a tag
        # the renderer draws 129 -> 20, none of the 20 NEW. Those 20 are two
        # residues this loop does not reach and does not widen -- 12 where a
        # later pass (`_split_into_scan_chunks()`'s boundaries,
        # `_mask_code_spans()`'s pairing) deletes what this one kept, and 8
        # where this scanner pairs an opener with a CLOSER mistune does not
        # accept, so the payload sits inside a block the renderer never drew.
        # Documents reporting a link or tag the renderer does NOT draw:
        # 10,276 -> 34,682. That is a 3.4x rise in phantoms and it is the
        # right trade, but only because of what the two failures
        # cost: a phantom is a red link and a `/check-links` line somebody
        # can see, while a deletion is an absent backlink, a missing graph
        # edge, and `move_page(rewrite_links=True)` reporting success while
        # leaving a visible link pointing at the old name. The price is
        # real and is written down (SPEC §5.3.4, the wiki's
        # Moving-and-External-Edits): a `[[link]]` an author wrote inside an unclosed fence
        # now gets rewritten by a move.
        #
        # The delimiter RUNS stay blanked. Not for symmetry -- because
        # `_FENCE_CLOSE_RE` matches a backtick/tilde run and trailing
        # whitespace and nothing else, so such a line cannot CONTAIN a link
        # or a tag and restoring it would buy no coverage, while leaving
        # both runs visible would let `_mask_code_spans()` pair them and
        # blank everything between -- re-deleting exactly what this loop
        # just restored.
        #
        # `lines` is this function's INPUT, which `_mask_code()` has already
        # run `_LIST_FENCE_RE.sub()` over. Restoring from it puts back that
        # view, not the author's page; do not "fix" this to read `source`.
        #
        # `out` takes exactly one entry per input line on every path above
        # -- the blockquote-drop and list-dedent branches do not append,
        # they clear the state and fall through to a branch that does -- so
        # its indices ARE line indices, and one `int` is the whole rollback.
        for index in range(fence_open + 1, len(out)):
            _depth, body = _blockquote_nesting_depth_and_rest(lines[index])
            if _FENCE_CLOSE_RE.match(body) is None:
                out[index] = lines[index]
    return "\n".join(out)


#: An inline code span. CommonMark (§6.1) matches a backtick RUN only
#: against a closing run of EXACTLY the same length -- hence `(?<!`)` on
#: BOTH sides of the closer, not just `(?!`)` on the right (round 45).
#: With the left-hand guard missing, a single-backtick opener happily
#: closed on the SECOND backtick of a later ` `` ` pair, which CommonMark
#: says cannot close it at all: `` "a`b ... [[Link]] ... ``x``" `` blanked
#: a link mistune really renders. Same class of drop as the block-boundary
#: one `_mask_code` fixes, one level down.
#:
#: The OPENER carries `(?<![\\`])`, one lookbehind doing two jobs. The
#: backtick half is the mirror of the closer's: a run of two backticks
#: cannot be opened on its SECOND one, or a `` `` `` pair opens a
#: one-backtick span that then closes on any stray backtick later in the
#: paragraph -- blanking everything between, links included.
#:
#: The backslash half: a backslash-escaped backtick is literal text
#: and cannot open a span. `\`` is ordinary in a wiki that documents its
#: own markup, and without this guard one of them paired with an unrelated
#: stray backtick further down the same paragraph and blanked everything
#: between. `_mask_escapes()` (below) has already blanked genuine escape
#: PAIRS by the time this runs, so this lookbehind is the belt to that
#: braces -- it also covers a backslash this module chose not to treat as
#: an escape.
#:
#: The body may cross a line but NOT a blank one: a blank line ends the
#: paragraph, so an unterminated backtick cannot swallow the rest of the
#: document as code. Caught by an existing regression test
#: (`test_extract_tags_finds_a_tag_hidden_by_multiline_math_that_never_completes`)
#: -- a plain `.+?` under DOTALL masked a tag that mistune really does
#: render, turning this fix's phantom-link problem into the strictly worse
#: dropped-link one. `\n(?![ \t]*\n)` is the whole guard: a newline is only
#: consumed when the next line has something on it.
_CODE_SPAN_RE = re.compile(r"(?<![\\`])(?P<ticks>`+)(?!`)(?:[^\n]|\n(?![ \t]*\n))+?(?<!`)(?P=ticks)(?!`)")

#: A backslash escape: a backslash plus one ASCII-punctuation character,
#: the exact set CommonMark §2.4 says may be escaped. Blanked (as a PAIR,
#: same length) before code spans and before this module's own wikilink/
#: tag scan, because an escaped delimiter is literal text to the renderer:
#: `\[[Target]]` is not a link, `\#tag` is not a tag, and `` \` `` cannot
#: open a code span. Blanking the pair also gets the odd/even backslash
#: rule right for free -- in `\\[[Target]]` the leading `\\` is consumed as
#: one escaped BACKSLASH, leaving `[[Target]]` intact as the real link it
#: is (pinned by
#: `test_extract_wikilinks_even_backslash_count_before_bracket_is_still_a_real_link`).
_ESCAPE_RE = re.compile(r"\\[!-/:-@\[-`{-~]")

#: A line indented enough to be CommonMark §4.4 indented-code content:
#: four spaces, or one tab (a tab advances to the next 4-column stop, so a
#: leading one always clears the four-column threshold on its own).
_INDENTED_CODE_LINE_RE = re.compile(r"^(?: {4}|\t)")

#: A CommonMark §5.2 list-item marker: bullet or ordered, at most three
#: spaces of indentation (four would make it indented code instead), and
#: followed by whitespace or end-of-line. The trailing-space requirement is
#: what keeps `-- a dash rule` and `1.5 metres` from reading as list items.
_LIST_MARKER_RE = re.compile(r"^ {0,3}(?:[-*+]|\d{1,9}[.)])(?:[ \t]|$)")

#: The same marker shape with NO limit on leading indentation. Only ever
#: applied to a line already known to sit inside an open list, where a nested
#: marker legitimately starts past column three -- at document level that
#: indentation would make it indented code instead, which is why
#: `_LIST_MARKER_RE` above keeps the limit.
_NESTED_LIST_MARKER_RE = re.compile(r"^([ \t]*)([-*+]|\d{1,9}[.)])([ \t]*)")

#: `_list_content_indent()` saying "there is a list item here but its content
#: indent cannot be computed". CommonMark expands tabs to four-column stops,
#: so a tab's width depends on the column it lands in; rather than reimplement
#: that, the caller stops masking for the rest of the list. Under-masking is
#: the safe direction (see `_mask_indented_code_blocks`).
#:
#: Reached by a tab AFTER the marker (`-<tab>item`) at any level, and by a tab
#: BEFORE it only once a list is already open. At document level a leading tab
#: means `_LIST_MARKER_RE` does not match at all, so the line is not a list
#: item -- it is indented code, and saying "unknown" there would stop masking
#: a block that masks correctly. Measured; the obvious reading of this comment
#: was wrong before it said so.
_INDENT_UNKNOWN = -1


def _indent_reaches(line: str, columns: int) -> bool:
    """Whether `line` is indented at least `columns` spaces.

    At document level the question is `_INDENTED_CODE_LINE_RE`'s, and it is
    ASKED of that pattern rather than reimplemented -- otherwise the constant
    naming "what counts as indented code" would still sit there for a reader
    to trust while nothing consulted it. (A hand-written version came first
    and was checked equivalent across every space/tab prefix up to five
    characters; delegating made that check moot, which is the point.)

    `columns` is only ever exactly 4 or at least 6 -- a list item's content
    starts at column 2 at the shallowest, so the raised bar starts at 6. The
    comparison is written `<= 4` rather than `== 4` so that a future caller
    passing something smaller still gets the document-level answer instead of
    falling into the space-counting branch, where a tab would stop counting
    as code.

    Inside a list the bar is higher and a tab can no longer settle it (its
    width depends on the column it lands in), so a tab-indented line simply
    does not clear a raised bar. That is the under-masking direction, which is
    the safe one.
    """
    if columns <= 4:
        return _INDENTED_CODE_LINE_RE.match(line) is not None
    return len(line) - len(line.lstrip(" ")) >= columns


def _list_content_indent(line: str, *, nested: bool) -> int | None:
    """The column a CommonMark list item's own content starts at, or None.

    `- item` puts content at column 2, `10.   item` at column 6. The rule is
    marker end plus the following spaces, except that five or more spaces (or
    a marker with nothing after it) means the content starts one column after
    the marker -- the rest is an indented code block INSIDE the item.

    Returns `_INDENT_UNKNOWN` when a tab makes the width column-dependent, and
    None when the line is not a list item at all (`-foo` has no space after
    its marker, so it is a paragraph that happens to start with a dash).

    `nested` says whether a list is already open. When it is not, the line
    must also satisfy `_LIST_MARKER_RE` -- at most three spaces of
    indentation, no tab -- because past that CommonMark reads it as indented
    code, and calling it a marker would stop masking a block that was masked
    correctly before this change.

    That second pattern is consulted only AFTER the nested one matched, which
    is what keeps it off the hot path: an ordinary prose line costs one regex
    here, not two. The first version of this ran both on every line, and the
    difference is worth stating in the units that are actually measurable --
    over 60 of this wiki's pages (the first 60 by path, ~816K characters),
    `extract_wikilinks` went from 10,834 regex matches to 11,192 (+3.3%), the
    whole increase being 358 calls on lines that already look like a marker. Wall clock moved by roughly 5%,
    which on this machine is at the noise floor and should not be quoted more
    precisely than that. It is a constant factor on a per-request O(pages)
    cost the design already accepts (§4.1), spent to stop the graph reporting
    links nobody wrote.

    This is the one piece of list parsing `_mask_code()` does, and it is
    bounded on purpose: it reads ONE line and never tracks item lifetime. What
    the caller does with it is monotone -- a larger content indent always
    masks less -- so an under-read of the list structure cannot turn content
    into code.

    EVERY marker on the line is read, not just the first -- round 51, and the
    sentence above is why it has to be. A sublist opened on its parent's own
    marker line (`- - item`, `1. - item`) is two items, and stopping at the
    first one recorded the OUTER item's content indent: `code_indent` came out
    2+4=6 instead of 4+4=8, so a six-space continuation paragraph -- item
    content in CommonMark, and rendered as a live `<a class="wikilink">` --
    was blanked as code. Under-reading the INDENT lowers the bar and masks
    MORE; only under-reading the DEPTH masks less, and this function reads
    both. Each step is the same one-marker read, asked of what the previous
    marker left, and it stops at the first thing that is not a marker.
    """
    indent = 0
    while True:
        step = _one_list_content_indent(line[indent:], nested=nested or indent > 0)
        if step is None:
            return indent or None
        if step == _INDENT_UNKNOWN:
            return _INDENT_UNKNOWN
        indent += step


def _one_list_content_indent(line: str, *, nested: bool) -> int | None:
    """One marker's worth of `_list_content_indent()` above -- see there."""
    match = _NESTED_LIST_MARKER_RE.match(line)
    if match is None:
        return None
    leading, marker, gap = match.groups()
    if not gap and match.end() < len(line):
        return None
    if not nested and _LIST_MARKER_RE.match(line) is None:
        # Asked of the constant rather than restated as "three spaces, no
        # tab": a second spelling of the document-level limit is how the two
        # drift apart, and this branch only runs on lines that already look
        # like a marker, so it costs nothing on the hot path.
        return None
    if "\t" in leading or "\t" in gap:
        return _INDENT_UNKNOWN
    spaces = len(gap)
    return len(leading) + len(marker) + (spaces if 1 <= spaces <= 4 else 1)


#: The opening line of a CommonMark §4.6 type-6 raw HTML block. The tag
#: names come from mistune's OWN `BLOCK_TAGS`/`PRE_TAGS` rather than a
#: hand-copied list, the same reuse-don't-duplicate reasoning behind
#: importing `INLINE_MATH_PATTERN` above: this has to agree with the
#: renderer about which tags are block-level.
#:
#: This comment used to add that `<span>`/`<br>` are "inline, absent from
#: that list -- markdown inside them IS parsed", offered as the exact
#: distinction a hand-maintained copy would get wrong. Round 50 measured
#: that the sentence itself was the thing that was wrong: an inline tag
#: alone on a line at a BLOCK START opens a CommonMark type-7 block in
#: mistune too, and markdown inside one is not parsed at all. See
#: `_HTML_TYPE7_OPEN_RE` just below.
#:
#: The tag name is followed by `(?![A-Za-z0-9-])` and NOT by a required
#: delimiter -- round 51, and the delimiter was the last hand-written part
#: of this pattern still narrower than the rule it models.
#: `BlockParser.SPECIFICATION["raw_html"]` is
#: `^ {0,3}(</?[A-Za-z][A-Za-z0-9-]*|<!--|<\?|<![A-Z]|<!\[CDATA\[)`: it takes
#: the LONGEST tag-name run and requires nothing after it, and
#: `parse_raw_html` then looks that run up in `BLOCK_TAGS`/`PRE_TAGS`. So
#: `<div[[Alpha]]` opens a type-6 block in the renderer -- the AST is one
#: `block_html` token and the page shows `&lt;div[[Alpha]]` with no anchor
#: -- while `(?:[ \t/>]|$)` matched nothing here, both extractors read the
#: block as prose, and `retarget_wikilinks()` rewrote the literal text a
#: reader can SEE. The lookahead is the same "longest run" rule spelled as
#: a boundary: `<divx` is still not `div` (`x` is a tag-name character),
#: `<div[`, `<div"` and `<div` at end of line all are.
_HTML_BLOCK_OPEN_RE = re.compile(
    r"^ {0,3}</?(?:" + "|".join(sorted(BLOCK_TAGS + PRE_TAGS)) + r")(?![A-Za-z0-9-])",
    re.IGNORECASE,
)

#: The opening line of a CommonMark §4.6 type-**7** raw HTML block: ANY
#: complete open or close tag, alone on its line but for whitespace.
#: Round 50.
#:
#: `_HTML_BLOCK_OPEN_RE` above cannot see one -- it is the `BLOCK_TAGS`/
#: `PRE_TAGS` set, and type 7 is by definition every OTHER tag name. But
#: `parse_raw_html` implements it (its `# rule 7` branch, reached for any
#: name outside those two sets), and the block it opens runs to the next
#: blank line with everything inside it rendered as escaped literal text.
#: Both extractors read those lines as live prose, so `"<br>\nSee
#: [[Alpha]] and #realtag\n"` renders no anchor at all while reporting a
#: link and a tag -- a `/graph` edge nobody wrote, a `/check-links`
#: "missing page" invented out of escaped text, and (worst)
#: `retarget_wikilinks()` rewriting `[[Alpha]]` inside a block where the
#: reader can SEE the literal old text.
#:
#: Built out of mistune's own `HTML_TAGNAME`/`HTML_ATTRIBUTES`, and it
#: mirrors `_OPEN_TAG_END`/`_CLOSE_TAG_END` -- the two patterns that
#: decide the branch -- rather than CommonMark's prose, because they
#: differ: neither allows the `/` of a self-closing tag before the `>`,
#: so `<br/>` and `<span/>` are NOT openers in this renderer (measured)
#: even though CommonMark says they are. Trailing spaces or tabs are
#: allowed, any trailing NON-space is not (`<kbd>Ctrl</kbd>` is ordinary
#: prose), and four leading spaces make the line indented code instead.
#:
#: Type 7 is the one HTML block kind that may NOT interrupt a paragraph
#: (`parse_raw_html` calls `state.append_paragraph()` before its rule-7
#: branch, and returns early when one is open), which is why this is only
#: ever asked of a line that STARTS a chunk -- `"Intro\n<span>\n[[Alpha]]"`
#: keeps the link live and must keep reporting it.
#:
#: "A chunk head is a block start" was an assumption when this was written
#: and is enforced as of round 51: the round-50 boundary after a whole-line
#: `![[...]]` promoted the next line to a chunk head while mistune had an
#: OPEN paragraph there (`render._parse_embed_block` returned `m.end()`,
#: leaving the newline behind), so `"![[Note]]\n<span>\nSee [[Alpha]]\n"`
#: kept the link live and this pattern blanked it. That rule now consumes
#: its own line.
_HTML_TYPE7_OPEN_RE = re.compile(
    r"^ {0,3}(?:<" + HTML_TAGNAME + HTML_ATTRIBUTES + r"|</" + HTML_TAGNAME + r")[ \t]*>[ \t]*$",
)

#: The CommonMark §4.6 HTML block kinds mistune ends at an explicit CLOSING
#: MARKER rather than at a blank line -- types 1 (`<pre>`/`<script>`/
#: `<style>`/`<textarea>`), 2 (`<!--`), 3 (`<?`), 4 (`<!X`) and 5
#: (`<![CDATA[`) -- as `(opener, closer)` pairs. Round 49.
#:
#: `_HTML_BLOCK_OPEN_RE` above cannot stand in for these. It is built from
#: `BLOCK_TAGS`/`PRE_TAGS`, so it never sees `<!--`, `<?`, `<!X` or
#: `<![CDATA[` at all, and for the PRE_TAGS it does see it says only "a
#: block opens here", which is all round 48's flag reset needed. Where the
#: block ENDS is the part this module was missing, and both halves of the
#: scan needed it:
#:
#: - the chunk splitter had no boundary at one, so `_INLINE_HTML_RE`'s
#:   four cross-line alternatives (and `_CODE_SPAN_RE`, and `_COMMENT_RE`)
#:   paired ACROSS a paragraph break mistune really makes, blanking real
#:   rendered links and tags -- measured on `"Note <!-- x\n"
#:   "<!DOCTYPE html>\n[[Real Page]] #realtag -->\n"`, which renders three
#:   paragraphs, the last one carrying a live wikilink and a live tag,
#:   while both extractors returned nothing;
#: - and `is_html_block_open` was False on such a line, so an open
#:   blockquote's depth was not reset and the next `> [!type]` line was
#:   scanned as prose even though mistune had closed the quote and rendered
#:   a real callout with an escaped, inert title -- the phantom direction.
#:
#: Mirrors `BlockParser.parse_raw_html`/`_parse_html_to_end` exactly: the
#: block runs to the END OF THE LINE carrying the closing marker, the
#: search for that marker starts after the opener, and the type-1 closer is
#: the opener's own tag name LOWERCASED (mistune builds `"</" + tag + ">"`
#: and looks for it with a case-sensitive `str.find`, so `<PRE>x</PRE>`
#: genuinely does not close). A block with NO closer runs to end of
#: document in mistune; `_raw_html_block_lines()` deliberately leaves that
#: one alone -- see there.
_RAW_HTML_BLOCK_KINDS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^ {0,3}<!--"), "-->"),
    (re.compile(r"^ {0,3}<\?"), "?>"),
    (re.compile(r"^ {0,3}<!\[CDATA\["), "]]>"),
    (re.compile(r"^ {0,3}<![A-Z]"), ">"),
    *((re.compile(r"^ {0,3}<" + tag + r"(?![A-Za-z0-9-])", re.IGNORECASE), "</" + tag + ">") for tag in PRE_TAGS),
)

#: mistune's OWN `BlockParser.BLOCK_HTML`, imported rather than hand-copied
#: for the same reason every other pattern constant in this module is.
#: `extract_block_quote()` is the authority on which non-`>` line ENDS an
#: open blockquote, and its `break_sc` is exactly
#: `blank_line | thematic_break | fenced_code | list | block_html` -- so
#: `BLOCK_HTML`, and not `_HTML_BLOCK_OPEN_RE` above, is what answers that
#: question for a raw-HTML line. The two are NOT the same set: `BLOCK_TAGS`
#: are in both, but `PRE_TAGS` are in `_HTML_BLOCK_OPEN_RE` and NOT in
#: `BLOCK_HTML`, so `"> quote\n<pre>y</pre>\n> [!note] Title ...\n"` keeps
#: the quote open and renders that third line as ordinary paragraph text
#: with its link and tag LIVE -- measured, and the extractors returned
#: nothing at all for it.
_BLOCK_HTML_RE = re.compile(BlockParser.BLOCK_HTML, re.MULTILINE)


def _excluding_would_strand_an_html_opener(lines: list[str], line_index: int) -> bool:
    """Whether excluding `lines[line_index]` from every chunk would leave a
    `_HTML_BLOCK_OPEN_RE` opener as the FIRST line of the next chunk --
    round 49, the one boundary the two new excluded-line branches in
    `_split_into_scan_chunks()` must not create.

    `_mask_code()` blanks a whole chunk that STARTS with such an opener,
    and round 48 measured that this is wrong inside a list or a quote,
    where mistune ends the type-6 block early instead of at the next blank
    line. A line that was previously mid-chunk is harmless there; promoting
    it to a chunk START is what makes the blanking bite. Measured on
    `"1. item [[Eta]] #tg\\n$$E=mc^2$$\\n</div>\\n5. item [[Zeta]] #tf\\n"`,
    where the list is still open, mistune renders all four links and tags
    live, and the new `$$` boundary put `</div>` at the head of a chunk
    that then swallowed `[[Zeta]]` and `#tf`.

    Declining the boundary just leaves those lines exactly as they were
    before round 49 -- a narrower gap, in this module's usual direction.
    """
    return line_index + 1 < len(lines) and _HTML_BLOCK_OPEN_RE.match(lines[line_index + 1]) is not None


def _raw_html_block_lines(lines: list[str]) -> dict[int, bool]:
    """Every line covered by a CLOSED `_RAW_HTML_BLOCK_KINDS` block, mapped
    to whether that block's opener also CLOSES an open blockquote
    (`_BLOCK_HTML_RE`, mistune's own break set). Round 49.

    An UNCLOSED one is deliberately not reported, even though mistune runs
    it to end of document: this set is used to EXCLUDE lines from every
    scan chunk, and excluding the rest of the document on the strength of a
    stray `<!--` is the deletion direction this module's masking rules
    exist to avoid. Requiring the closer keeps the residual failure on the
    phantom side, the same trade `_LIST_FENCE_RE` already makes for a
    fence opened on a list-item marker line.

    Only the FIRST kind whose opener matches is tried, mirroring
    `parse_raw_html`'s own if-chain, and the scan then resumes on the line
    after the block. The `no_closer_from` memo is what keeps this linear:
    without it, a document of N `<!--` lines with no `-->` anywhere would
    scan to end of document from each one in turn -- the O(n^2) shape
    round 38 and round 41 each had to fix once already in this module.
    """
    covered: dict[int, bool] = {}
    no_closer_from: dict[int, int] = {}
    count = len(lines)
    index = 0
    while index < count:
        for kind, (opener, closer) in enumerate(_RAW_HTML_BLOCK_KINDS):
            match = opener.match(lines[index])
            if match is None:
                continue
            if no_closer_from.get(kind, count) <= index:
                break
            end = index
            found = lines[index].find(closer, match.end())
            while found == -1 and end + 1 < count:
                end += 1
                found = lines[end].find(closer)
            if found == -1:
                no_closer_from[kind] = index
                break
            # A MULTI-LINE block is only believed where it can be a
            # top-level one: the document's start, after a blank line, or
            # straight after another such block. Inside a list item or a
            # quote mistune ends a raw-HTML block early, and there a
            # multi-line span swallows lines the renderer still parses as
            # markdown -- measured on `"- item [[Theta]] #th\n<pre>\n"
            # "5. item [[Zeta]] #tf\n<pre>y</pre>\n"`, whose three links and
            # tags are all live. A block that opens and closes on ONE line
            # cannot swallow anything, so it needs no such context: its own
            # text is raw HTML in every reading, which is exactly why
            # `_INLINE_HTML_RE` already treats the same four kinds as
            # opaque.
            top_level = index == 0 or not lines[index - 1].strip() or (index - 1) in covered
            # The stranding check is asked ONCE, of the whole block, about
            # the line after its CLOSER -- see
            # `_excluding_would_strand_an_html_opener()`. Asked per line it
            # would split a block in half at its own closing tag (`</pre>`
            # is an `_HTML_BLOCK_OPEN_RE` match too), leaving the block's
            # interior as a chunk of its own that no longer starts with an
            # opener and so is scanned as prose.
            if (end == index or top_level) and not _excluding_would_strand_an_html_opener(lines, end):
                closes_a_quote = _BLOCK_HTML_RE.match(lines[index]) is not None
                covered.update(dict.fromkeys(range(index, end + 1), closes_a_quote))
            index = end
            break
        index += 1
    return covered


def _blank_text(text: str) -> str:
    """`_blank_span`'s plain-string twin -- same length, newlines kept."""
    return "".join(ch if ch == "\n" else " " for ch in text)


def _blank_span(match: re.Match[str]) -> str:
    r"""The matched text with every character replaced by a space, newlines kept.

    Same-length by construction, which is the whole contract: every masking
    pass here feeds `_scan_range()`, which indexes the masked copy with
    offsets computed from the REAL text. Newlines survive because line-
    anchored patterns downstream (`_TAG_RE`'s own `(?<!\S)` lookbehind, the
    chunk splitter's block signals) would otherwise see one enormous line.
    """
    return "".join(ch if ch == "\n" else " " for ch in match.group(0))


def _mask_code_spans(segment: str) -> str:
    """Blanks the inline code spans in ONE block's text, skipping any that
    a wikilink already claims.

    Round 45 found `_mask_code` had only half of mistune's leftmost rule
    (see `_mask_outside_wikilinks()` below): it blanked code spans
    unconditionally, including ones sitting INSIDE a wikilink that mistune
    resolves first. Verified directly against the renderer,
    ``[[Page#a `b` c]]`` renders as a live link whose heading keeps its
    backticks literally -- but the masking blanked them, so
    `extract_wikilinks()` reported a link with a mangled heading, and (with
    the tempered-class fix above) could even report one the renderer never
    produced. Walking the two rules in leftmost order instead makes this
    agree with the renderer in both directions.
    """
    return _mask_outside_wikilinks(segment, _CODE_SPAN_RE)


def _mask_escapes(segment: str) -> str:
    r"""Blanks the CommonMark backslash-escape PAIRS in ONE block's text,
    skipping any that a wikilink already claims.

    An escaped delimiter is literal text to the renderer, so blanking the
    pair is what keeps `\[[Target]]` from being counted as a link and
    `` \` `` from opening a code span -- see `_ESCAPE_RE`'s own comment for
    the full contract, which is unchanged.

    What changed in round 47 is WHERE it applies. This used to be one
    unconditional `_ESCAPE_RE.sub()` over the whole document, which is the
    exact half-of-the-rule mistake round 45 had already fixed one layer
    down for code spans: mistune's `escape` rule and its `wikilink` rule
    compete leftmost, and a wikilink triggering on `[` first consumes its
    whole span RAW -- the escape rule never runs inside it. Blanking an
    escape there disagreed with the renderer in two directions: a
    backslash immediately before the closing `]]` (`see [[Backup\]] here`)
    destroyed the match entirely, so a link the page really renders was
    missing from `PageRead.links`/`get_backlinks()`/the graph; and a
    backslash anywhere else in the span silently RENAMED the extracted
    target (`[[Page\|display]]` came back as `Page  display` while the
    renderer read a different name entirely, i.e. two different graph nodes
    for one link). The escaped display pipe a table cell needs
    (`[[page\|display]]`, `[[page#Heading\|display]]`) is the shape most
    likely to hit it.

    That escape is now MEANINGFUL to both sides rather than merely
    preserved: `link_parts()` removes it, so `[[Page\|display]]` extracts as
    `Page` and renders as `/wiki/Page.md`. This function is what lets it --
    blanking the pair here would delete the one character `link_parts()`
    reads, and the extractor would go back to naming a page the renderer
    never linked to. The sentence above said the rendered href was
    `Page\.md` until 2026-08-28, which was true of the unfixed renderer and
    is not true of this one; the point it was making -- that the two sides
    disagreed -- is unchanged.

    Per BLOCK, not per document, for the same reason `_mask_code_spans()`
    is: mistune's inline parser runs once per block, so the wikilink that
    gets to claim an escape has to be one that could really contain it.
    """
    # A block with no backslash at all -- the overwhelming common case --
    # cannot contain an escape pair, so it skips both searches and the
    # rebuild entirely.
    if "\\" not in segment:
        return segment
    return _mask_outside_wikilinks(segment, _ESCAPE_RE)


def _mask_outside_wikilinks(segment: str, pattern: re.Pattern[str]) -> str:
    """Blanks every `pattern` match in ONE block's text that a wikilink
    does not already claim -- the shared body of `_mask_code_spans()` and
    `_mask_escapes()` above, which differ only in the pattern they blank.

    Models mistune's actual inline scan, which is LEFTMOST-match across all
    registered rules: at each position the earliest-starting rule wins, and
    `wikilink`/`wikiembed` start on `[`/`!` while a code span starts on a
    backtick and an escape on a backslash, so neither can tie with a
    wikilink -- whichever comes first consumes its whole span and the other
    never sees inside it.
    """
    out: list[str] = []
    pos = 0
    # Both matches are CACHED and re-searched only once `pos` has moved
    # past them -- found auditing this in round 47. This loop used to run
    # `_WIKILINK_RE.search(segment, pos)` on every iteration, so a block
    # with many code spans and no wikilink re-scanned the entire remaining
    # segment once per span before failing every time: O(spans x length),
    # 59s for one 80KB paragraph of ~20,000 code spans, on a code path
    # (`extract_wikilinks()`/`extract_tags()`) that every `/graph` and
    # every backlinks render walks for every page in the vault. That is
    # exactly what `_SCAN_RE`'s own comment says it exists to prevent --
    # "NOT independent `.search(text, pos)` calls per loop iteration ...
    # each iteration's 'no match' search for the OTHER pattern had to
    # re-scan the entire remaining text from scratch" -- reintroduced one
    # layer down. Caching is sound because `pos` only ever advances, so
    # the earliest match at or after a smaller position is still the
    # earliest at or after a larger one as long as it has not been passed;
    # and a search that found nothing from an earlier position can never
    # find something from a later one, which is why a `None` is final and
    # is never re-searched at all.
    span: re.Match[str] | None = None
    link: re.Match[str] | None = None
    span_stale = True
    link_stale = True
    while True:
        if span_stale:
            span = pattern.search(segment, pos)
            span_stale = False
        if span is None:
            break
        if link_stale:
            link = _WIKILINK_RE.search(segment, pos)
            link_stale = False
        if link is not None and link.start() < span.start():
            # The wikilink is claimed first, so everything up to its end --
            # backticks included -- is link text, not code. Resume after it
            # rather than at its start, so a code span the link happens to
            # contain can't be re-found on the next iteration.
            out.append(segment[pos : link.end()])
            pos = link.end()
            span_stale = span.start() < pos
            link_stale = True
            continue
        out.append(segment[pos : span.start()])
        out.append(_blank_span(span))
        pos = span.end()
        span_stale = True
        link_stale = link is not None and link.start() < pos
    out.append(segment[pos:])
    return "".join(out)


def _mask_code(text: str, chunks: list[tuple[int, int]] | None = None, *, source: str | None = None) -> str:
    """Blanks fenced code blocks and inline code spans, same length.

    Without this, `extract_wikilinks()` and `extract_tags()` disagree with
    the renderer about the one place documentation most needs them to
    agree: a page DESCRIBING this wiki's syntax. mistune gives inline code
    precedence over every inline rule, so a wikilink in backticks renders
    as literal `<code>` text -- but these extractors are a raw regex scan
    that never knew about code, so the same span was counted as a real
    link. It reached the link graph as an unresolved target and the page
    looked broken while rendering perfectly. Found by writing exactly such
    a page: four phantom "missing pages" appeared in the wiki-wide graph.
    `%%comments%%` and math were already excluded here; code was the gap.

    Fences are masked BEFORE spans, matching CommonMark precedence -- a
    backtick inside a ``` block is code content, not a span delimiter, and
    masking spans first would let one consume text across the fence.

    Indented (4-space) code blocks are masked too, by
    `_mask_indented_code_blocks()` -- see there. This paragraph used to say
    they deliberately were not, because telling one from list continuation
    needs block context this module does not have and guessing wrong would
    silently DROP a real link. That constraint still holds and is exactly
    how that function is written: it masks strictly less than CommonMark
    would (never inside an open list, never without a preceding blank
    line), so where it is wrong it leaves a visible phantom rather than
    deleting a real link.

    Code SPANS are masked one block at a time, not across the whole
    document -- round 45, and this is the "strictly worse" failure above
    actually happening. `_CODE_SPAN_RE` only refuses to cross a BLANK
    line, but a heading, a blockquote, a list item and a thematic break
    all end a paragraph in CommonMark too, and mistune's inline parser is
    invoked once per block, so a backtick can never pair with one in a
    different block. Unpaired backticks are ordinary in prose (``the ` character``),
    and two of them straddling a heading used to blank everything
    between -- deleting real, rendered links from `PageRead.links`,
    `get_backlinks()` and the wiki-wide graph with nothing to notice it.
    Reusing `_split_into_scan_chunks()` (which already approximates
    exactly these boundaries, and which `_scan_real_content()` already
    trusts for the same purpose) confines each search to one block.

    `chunks` lets a caller that has ALREADY computed those boundaries pass
    them in. `_scan_real_content()` does, and must: it hands this function
    a footnote-MASKED copy while splitting the REAL text, and recomputing
    here from the masked copy would land on different boundaries (a blanked
    footnote definition reads as blank lines).

    `source` is the same argument for `_mask_indented_code_blocks()`, which
    reads its block state off the ORIGINAL text and blanks in the masked
    one, and round 50 measured the omission: with no way to say otherwise
    this function passed its own already-footnote-blanked `text` as
    `source`, so a definition line read as a BLANK line, the line after it
    satisfied "a run must start after a blank line", and an indented lazy
    paragraph continuation mistune renders as live markdown was masked as
    code. `"Some claim.[^1]"`, then `"[^1]: the source"`, then a five-space-
    indented `"[[Alpha]] #realtag"` lost its wikilink that way while `extract_tags()` -- which re-scans
    without the footnote mask -- kept the tag, so the two extractors
    contradicted each other about one paragraph. `None` means `text` is its
    own source, which is what every other caller wants.

    Fences are masked before spans and outside the per-block loop, since a
    fenced block is block-level and legitimately spans many chunks.

    A raw HTML BLOCK is blanked, for the same reason and in the same pass:
    its content is raw HTML, never inline markdown, so mistune renders a
    `[[Link]]` inside one as literal text (escaped, since this app builds
    its renderer with `escape=True`) while an unmasked scan counted it as a
    real link. Recognized only when a chunk STARTS with the opening tag,
    which is what makes this safe: chunk boundaries are already at least as
    fine as the blank line that ends a CommonMark type-6 HTML block, so the
    worst this can do is mask too LITTLE.

    That last claim depends on which lines get to START a chunk, and round
    49 measured it failing when a NEW boundary promotes an opener that was
    previously mid-chunk: inside a still-open list mistune ends the type-6
    block early, and blanking the whole chunk then deleted a live link and
    tag. `_excluding_would_strand_an_html_opener()` is what keeps the
    sentence above true rather than weakening this branch.

    It depends on the reverse too -- that no boundary lands INSIDE an open
    block -- and round 51 measured that failing in both directions at once.
    `"<br>\\n# See [[Alpha]] and #realtag\\n"` put the heading's line at the
    head of a chunk that no longer began with the opener, so escaped text
    was scanned as live prose (and `retarget_wikilinks()` rewrote it); the
    round-50 boundary at a whole-line `![[...]]` did the same from inside
    an open `<div>` block. `_split_into_scan_chunks()`'s `html_block_depth`
    is what makes the sentence true again -- it makes no boundary at all
    between an opener at a chunk head and the blank line that ends its
    block -- and `_nothing_is_open_above()` declines the embed boundary for
    the same reason one level up.

    It also depends on the block ENDING where its chunk does, and this
    paragraph said "blanked wholesale" until round 50 measured that too:
    the blank line is only type 6's terminator, and a type-1..5 block ends
    at an explicit closing marker that can sit anywhere inside the chunk.
    `_mask_chunk()` is where each chunk is now masked, and it stops the
    blanking at the closer -- see there for the two shapes.
    """
    # Line endings first, before any pattern here reads a line shape --
    # see `_crlf_canonical()` for the round-47 finding this closes. Free
    # (one substring scan, no copy) on LF-only content, and length-
    # preserving either way, so `chunks` stays valid against it.
    text = _crlf_canonical(text)
    source = text if source is None else _crlf_canonical(source)
    # List-opened fences first (they need a whole-block match, see
    # `_LIST_FENCE_RE`), so the line scanner cannot mistake such a block's
    # own closing fence for an opener.
    masked = _mask_indented_code_blocks(
        mask_fenced_blocks(_LIST_FENCE_RE.sub(_blank_span, text)),
        source=source,
    )
    if chunks is None:
        chunks = _split_into_scan_chunks(text)
    out: list[str] = []
    prev = 0
    for start, end in chunks:
        out.append(masked[prev:start])
        out.append(_mask_chunk(masked[start:end]))
        prev = end
    out.append(masked[prev:])
    return "".join(out)


def _explicitly_closed_raw_html_end(segment: str) -> int | None:
    """Where the raw-HTML block `segment`'s FIRST line opens actually ENDS,
    as an offset into `segment` just past that block's last newline -- or
    `None` when the block runs to the end of `segment` anyway, which is
    what `_mask_code()` already assumed of every opener.

    Only `_RAW_HTML_BLOCK_KINDS` -- CommonMark types 1..5 -- can end before
    a chunk does. A type-6 block (`<div>`, `<table>`, ... ) ends at a blank
    line, and a blank line is always a chunk boundary, so for those this
    correctly returns `None` and the whole chunk is blanked as before.

    Only the FIRST kind whose opener matches is tried, and the closer is
    searched for from just after the opener, both mirroring
    `parse_raw_html`/`_parse_html_to_end` exactly -- the same reading
    `_raw_html_block_lines()` above is built on. A kind with NO closer runs
    to end of document in mistune, so it too returns `None`.

    The first line is quote-STRIPPED before the opener is matched (the
    caller's own reading of a chunk head) but the closer is searched for in
    the raw `segment`: a `>` marker can never fall inside a closing tag,
    and mistune finds the closer with a plain `str.find` over the quote's
    own already-stripped text.
    """
    line = segment.split("\n", 1)[0]
    _depth, first = _blockquote_nesting_depth_and_rest(line)
    marker_offset = len(line) - len(first)
    for opener, closer in _RAW_HTML_BLOCK_KINDS:
        match = opener.match(first)
        if match is None:
            continue
        found = segment.find(closer, marker_offset + match.end())
        if found == -1:
            return None
        line_end = segment.find("\n", found + len(closer))
        return None if line_end == -1 else line_end + 1
    return None


def _mask_chunk(segment: str) -> str:
    """One `_split_into_scan_chunks()` chunk, masked.

    A chunk that STARTS with a raw-HTML opener is blanked wholesale -- see
    `_mask_code()`'s docstring for why that is safe for the type-6 blocks
    the branch was written for. It is NOT safe for the types (1..5) that
    end at an explicit CLOSING MARKER rather than at a blank line, and
    round 50 measured both ways it bites. `"<pre>\\n</pre>\\n<pre>\\n"
    "</pre>\\n[[Delta]]"` is one chunk whose first line opens a block the
    renderer ends on line 2, and blanking all of it deleted a live
    `[[Delta]]`; `"> <pre>x</pre>\\n#realtag [[Alpha]]\\n"` is the same
    shape inside a quote, where `PRE_TAGS` are absent from mistune's own
    `BLOCK_HTML` break set so the quote stays OPEN and the next line is a
    lazy continuation rendered as markdown, link and tag live.

    So the blanking stops where the block does and the REST of the chunk is
    masked as ordinary content -- iteratively, since the line after one
    such block may open another (which is exactly why
    `_raw_html_block_lines()` declined to cover either of the two `<pre>`
    blocks above: its `top_level` test asks whether the previous line is
    already `covered`, and the first block had just been declined by the
    stranding check). Masking strictly less than before, so nothing that
    used to be found stops being found.
    """
    pieces: list[str] = []
    while segment:
        _depth, first = _blockquote_nesting_depth_and_rest(segment.split("\n", 1)[0])
        # `_HTML_TYPE7_OPEN_RE` too, as of round 50 -- see there. A type-7
        # block ends at a blank line exactly like a type-6 one, so the
        # whole-chunk blanking below is right for it unchanged, and asking
        # only at a chunk HEAD is what keeps mistune's "type 7 may not
        # interrupt a paragraph" rule: a mid-paragraph `<span>` line is
        # never a chunk's first line.
        if not (_HTML_BLOCK_OPEN_RE.match(first) or _HTML_TYPE7_OPEN_RE.match(first)):
            # Escapes are blanked AFTER fences and BEFORE spans: a backslash
            # inside a fenced block is literal code (already blanked either
            # way), whereas an escaped backtick outside one must not open a
            # span. Inside this per-chunk loop as of round 47, no longer as one
            # `_ESCAPE_RE.sub()` over the whole document -- see
            # `_mask_escapes()` for the finding, and for why a block boundary
            # is the right scope. Only the chunks are escape-masked, which is
            # the whole of what is ever scanned: `_scan_range()` and
            # `extract_tags()`'s own `_TAG_RE` sweep are both bounded by these
            # same `(start, end)` spans, and the only character either of them
            # reads outside one is `_TAG_RE`'s lookbehind at `start - 1`, which
            # every excluded line -- and every raw-HTML block blanked here --
            # ends on a newline to leave.
            pieces.append(_mask_code_spans(_mask_escapes(segment)))
            break
        block_end = _explicitly_closed_raw_html_end(segment)
        if block_end is None:
            pieces.append(_blank_text(segment))
            break
        pieces.append(_blank_text(segment[:block_end]))
        segment = segment[block_end:]
    return "".join(pieces)


def _table_cell_count(line: str, *, pipe_style: bool) -> int | None:
    """How many cells mistune's table plugin splits `line` into, or `None`
    when the line is not a row of a table of that style at all.

    Mirrors `_strip_pipe_table_row()`/`_strip_table_line()` followed by
    `_split_table_cells()`: the outer pipes of a pipe-style row are
    required and then dropped, an nptable row only has to contain a pipe,
    and the split is on every pipe not preceded by an odd number of
    backslashes.
    """
    text = line.rstrip("\n").rstrip(" \t")
    if pipe_style:
        if not text.startswith("|") and text[:1] in (" ", "\t"):
            text = text.lstrip(" ")
        if not text.startswith("|") or not text.endswith("|"):
            return None
        text = text[1:-1]
    elif not text or "|" not in text:
        return None
    cells = 1
    backslashes = 0
    for char in text:
        if char == "\\":
            backslashes += 1
            continue
        if char == "|" and backslashes % 2 == 0:
            cells += 1
        backslashes = 0
    return cells


def _table_row_line_indices(lines: list[str]) -> set[int]:
    """Every line index mistune's GFM table plugin claims as a table ROW.

    Where a table STARTS is `_split_into_scan_chunks()`'s own rule,
    deliberately reusing the same three predicates rather than re-deciding
    anything: a header line that is `_is_table_row_shaped()`, is neither
    blockquote- nor list-marker-shaped, and is FOLLOWED by an
    `_is_table_delimiter_row()`. See `_TABLE_PIPE_ROW_RE`'s module-level
    docstring for why each of those guards is there (`"> some text | more
    text"` and `"5. Col1 | Col2"` are both NOT tables in the real
    renderer).

    Only the HEADER has to be as wide as the delimiter row. A body row of any
    width is still a row: `render._patch_table_rows()` pads or folds it.
    """
    rows: set[int] = set()
    count = len(lines)
    index = 0
    while index < count:
        line = lines[index]
        if not (
            not _BLOCKQUOTE_RE.match(line)
            and not _LIST_START_RE.match(line)
            and _is_table_row_shaped(line)
            and index + 1 < count
            and _is_table_delimiter_row(lines[index + 1])
        ):
            index += 1
            continue
        pipe_style = bool(_TABLE_PIPE_ROW_RE.match(line))
        width = _table_cell_count(line, pipe_style=pipe_style)
        if width is None or _table_cell_count(lines[index + 1], pipe_style=pipe_style) != width:
            index += 1
            continue
        run = [index, index + 1]
        cursor = index + 2
        while cursor < count and _table_cell_count(lines[cursor], pipe_style=pipe_style) is not None:
            run.append(cursor)
            cursor += 1
        rows.update(run)
        index = cursor
    return rows


def _mask_block_structure_markers(masked: str, source: str) -> str:
    r"""`masked` with the characters mistune consumes as BLOCK STRUCTURE --
    a line's leading blockquote markers, and the cell delimiters of a GFM
    table row -- blanked to spaces. Same length. Round 50.

    This exists for exactly one reader, `_TAG_RE`'s `(?<!\S)` lookbehind,
    and it is the other half of an argument `extract_tags()` has made since
    round 28: that the lookbehind must see the REAL character preceding a
    run's start rather than an isolated substring's position 0. That is
    right for an INLINE neighbour (the `]` of an adjacent wikilink). It is
    exactly backwards for a character the BLOCK parser already ate: mistune
    runs its own identical lookbehind against the cell's or the quote
    line's extracted content, where the position really is start-of-string
    and the lookbehind really does succeed.

    So `"|Home|#realtag|"` inside a table and `">#realtag"` inside a quote
    both render a live tag chip while `extract_tags()` returned nothing --
    `/tags/<tag>` short by a page, `get_link_graph()`'s `page_tags` short a
    tag, and nothing anywhere signalling it. Padding the cell
    (`"| Home | #realtag |"`) or the marker (`"> #realtag"`) was the only
    difference.

    Blanking, not a second pattern: `_TAG_RE` stays the one spelling of
    what a tag is, and this is length-preserving, so every offset
    `_scan_real_content()` computed against the real text stays valid.

    Deliberately NOT applied to the copy `_scan_real_content()` scans:
    `_WIKILINK_RE` and `_COMMENT_RE` have no lookbehind, so nothing there
    reads a character it did not match, and a mask nobody needs is a mask
    that can only go wrong.
    """
    # `">#"`/`"|#"` are the whole of what this can change, and skipping on
    # them is exact rather than merely cheap. Blanking only ever matters at
    # the ONE position `_TAG_RE`'s lookbehind reads and mistune's does not:
    # the first character of a line's or a cell's content. If that character
    # is the tag's `#`, the character before it is the marker itself -- a
    # `>` or a `|`, since a marker followed by a SPACE already satisfies the
    # lookbehind and needs no help. Everywhere else the preceding character
    # really is the one mistune sees. This runs over every page in the vault
    # on every backlinks/graph/tag request, so the documents with neither
    # pair in them must not pay for two `split()`s and a `join()`.
    if ">#" not in masked and "|#" not in masked:
        return masked
    masked_lines = masked.split("\n")
    source_lines = source.split("\n")
    rows = _table_row_line_indices(source_lines) if "|#" in masked else set()
    out: list[str] = []
    for index, masked_line in enumerate(masked_lines):
        if index in rows:
            out.append(masked_line.replace("|", " "))
            continue
        if ">#" not in masked_line:
            out.append(masked_line)
            continue
        # The marker run is measured on the SOURCE line: a line inside a
        # fenced block is already all spaces in `masked` and would report
        # no marker at all.
        _depth, rest = _blockquote_nesting_depth_and_rest(source_lines[index])
        prefix = len(source_lines[index]) - len(rest)
        if prefix == 0 or masked_line[prefix : prefix + 1] != "#":
            out.append(masked_line)
            continue
        out.append(" " * prefix + masked_line[prefix:])
    return "\n".join(out)


#: How many blockquote levels `_mask_quoted_run()`/
#: `_mask_indented_code_blocks()` will unwrap before they stop recursing --
#: found auditing this in round 47. The two call each other once per `>`
#: level with nothing bounding the descent, so a single line carrying ~497
#: or more `>` characters exhausted CPython's frame limit and raised
#: `RecursionError` straight out of `extract_wikilinks()`/`extract_tags()`.
#: Those run over EVERY page on every backlinks/graph/tag request (the
#: deliberate no-persisted-index design), so one 600-byte file anywhere in
#: the vault -- and a vault is a real directory, so it can arrive by git
#: pull or Obsidian, and `PUT` writes the file before the 500 -- turned
#: `GET /graph` into a 500 for the whole wiki. The real renderer handles
#: the same input iteratively and fine, so this was a markup.py-only
#: crash. Stopping at the bound leaves the deeper content unmasked, which
#: is the safe direction this whole rule is built around (a phantom link
#: left in, never a real one dropped); 32 is far past any real document
#: and still leaves the frame budget nearly untouched.
_MAX_BLOCKQUOTE_MASK_DEPTH = 32


def _continues_an_open_blockquote_paragraph(line: str) -> bool:
    """Whether a non-blank line carrying NO `>` marker lazily continues the
    blockquote paragraph above it, rather than ending it. Round 51.

    mistune's `extract_block_quote` break set is
    `blank_line | thematic_break | fenced_code | list | block_html`
    (`_BLOCK_HTML_RE` is that last one, imported rather than restated), and
    an ATX heading is added here because this asks about the PARAGRAPH, not
    about the quote: a heading ends the paragraph while leaving the quote
    open, which is the state in which a following `>     x` line really is
    indented code.
    """
    return not (
        _THEMATIC_BREAK_RE.match(line)
        or _LIST_START_RE.match(line)
        or _FENCE_OPEN_RE.match(line)
        or _ATX_HEADING_RE.match(line)
        or _BLOCK_HTML_RE.match(line)
    )


def _mask_quoted_run(
    masked_lines: list[str], source_lines: list[str], depth: int = 0, *, prev_blank: bool = True
) -> list[str]:
    """One level of blockquote, unwrapped and handed back to
    `_mask_indented_code_blocks()`.

    `prev_blank` is the caller's answer to "is this run's first line a fresh
    block, or the continuation of a quote paragraph opened ABOVE the run?"
    -- round 51. It was hardcoded True, and a run whose quote was opened on
    a line the run does not contain then started with "a blank line came
    before me", the one state that opens an indented code block: measured on
    `"1. >quote\\n   >     See [[Alpha]]\\n"` (the quote opens on the LIST
    ITEM's own marker line, so the run begins on line 2) and on
    `">quote\\nlazy\\n>     #tag\\n"` (a lazy continuation ends the first run
    and the second one is the same paragraph), both of which render a live
    wikilink/tag and whose extractors returned nothing at all. Also
    `"- >e\\n  >     [[a]]"`, `">1. 1. m\\n>\\n>        [[a]]"` and
    `">>- - i\\n>>\\n>>       [[a]]"`.

    CommonMark defines a blockquote's content as a document in its own
    right, so an indented code block inside one is decided by exactly the
    same rules one level down -- including nested quotes, which recurse
    again, and callouts (`> [!note]`), which are blockquotes as far as this
    is concerned.

    Each line's own marker length is measured and re-attached individually
    rather than assumed uniform: `>x`, `> x` and `>` alone all appear in
    real prose and strip to different lengths. That is what keeps the
    result the same length as the input, which every masking step in this
    module must guarantee.

    A line whose marker cannot be stripped never reaches here (the caller
    ends the run at one), so the prefix arithmetic below always has a real
    marker to work with.
    """
    stripped_source = [rest for line in source_lines if (rest := _strip_one_blockquote_level(line)) is not None]
    prefixes = [len(line) - len(rest) for line, rest in zip(source_lines, stripped_source, strict=True)]
    stripped_masked = [line[width:] for line, width in zip(masked_lines, prefixes, strict=True)]
    body = _mask_indented_code_blocks(
        "\n".join(stripped_masked), source="\n".join(stripped_source), depth=depth, prev_blank=prev_blank
    ).split("\n")
    return [line[:width] + rest for line, width, rest in zip(masked_lines, prefixes, body, strict=True)]


def _mask_indented_code_blocks(  # noqa: C901 -- round-47 blockquote depth bound added a branch
    masked: str, source: str, depth: int = 0, *, prev_blank: bool = True
) -> str:
    """Blanks CommonMark §4.4 indented (4-space) code blocks in `masked`,
    deciding where they are from `source`. Same length, newlines kept.

    Until this existed, `extract_wikilinks()`/`extract_tags()` counted a
    `[[link]]` or `#tag` inside an indented block as real while the
    renderer showed it as code -- verified directly: `render_page_html`
    turns `"    [[Old]]\\n"` into `<pre><code>[[Old]]</code></pre>`. That
    phantom reached `PageRead.links`, `get_backlinks()` and the wiki-wide
    graph, and (once page moves existed) `retarget_wikilinks()` would
    rewrite the example inside such a block.

    `_mask_code()`'s docstring used to record this as deliberately unfixed,
    for a reason that is still the governing constraint here: telling an
    indented code block from LIST CONTINUATION needs block context, and
    guessing wrong in that direction silently DROPS a real link, which is
    strictly worse than the phantom being fixed. So the rule below is
    written to be wrong only in the safe direction -- it masks less than
    CommonMark would, never more:

    - A run must start after a BLANK line (or at the very start). An
      indented line following a non-blank one is a lazy paragraph
      continuation, not code, and is left alone.
    - While a list is open, a run must clear that list's own content indent
      by the same four columns CommonMark asks for at document level. `- x`
      puts content at column 2, so eight spaces under it is code and six is
      still item content. The list stays "open" until a non-blank line at
      column 0 arrives after a blank line -- the longest reasonable reading,
      chosen because staying in a list longer means masking LESS -- and the
      indent tracked is the DEEPEST item seen while it is open, never
      reduced. Both choices point the same way: a larger content indent
      raises the bar for calling something code, so an under-read of the
      list structure can only leave a phantom, never delete a real link.

      This replaces "inside a list, mask nothing", which was wrong about
      every in-list code block rather than only the hard ones. Measured
      against the renderer as oracle over 742 generated list shapes
      (markers, gap widths, three levels of nesting, tabs, top-level
      indented code that merely looks like a marker): the old rule
      disagreed with the renderer on 247 of them, this one on 24, and every
      one of those 24 is the safe direction -- a phantom left in place, not
      a link removed. Zero cases of masking content.

      A tab inside a marker's indentation stops masking for the rest of the
      list: CommonMark expands tabs to four-column stops, so the width
      depends on where the tab lands, and reimplementing that to save a few
      masked lines is not worth a rule that can be wrong in the unsafe
      direction.

      "An under-read can only leave a phantom" is a claim about the DEPTH,
      and round 51 measured it false for the INDENT, which is the other
      half of the same read: a sublist on its parent's own marker line
      (`- - item`) was recorded at the OUTER item's content indent, so
      `code_indent` came out 6 instead of 8 and a six-space continuation
      paragraph the renderer draws was blanked as code. A larger indent
      masks less; a SMALLER one masks more. `_list_content_indent()` now
      reads every marker on the line -- see there.
    - Blockquote content is handled by RECURSING: a run of `>`-prefixed
      lines has one level of marker stripped, this same function runs on
      what is left, and each line's original prefix is put back. A
      blockquote is a clean container -- CommonMark defines its content as
      a document in its own right -- so the same conservative rules apply
      unchanged one level down, and a callout (`> [!note]`) is just a
      blockquote here. Lines WITHOUT a `>` end the run (a lazy
      continuation is left to the outer pass), which again masks less.
      Where the run BEGINS is the caller's `prev_blank`, not a fresh block
      boundary -- round 51, see `_mask_quoted_run()`: a quote opened on a
      list item's own marker line (`1. >quote`), or continued lazily
      between two runs, leaves its paragraph open across a run this pass
      does not contain, and "a blank line came before me" is the one state
      that opens an indented code block.

    Length is preserved through the recursion because stripping removes a
    prefix of known length per line and the same prefix is re-attached to
    a body the recursive call returned at its original length.

    Decisions come from `source` (the original text) while the blanking is
    applied to `masked` (the copy whose fences are already blanked). Both
    have identical line structure, since every masking step in this module
    preserves length. Reading state off `masked` instead would lose the
    list markers that a blanked list-opened fence has already erased, and
    with them the list context this function relies on.

    `prev_blank` defaults True because the start of a document is a block
    boundary; only `_mask_quoted_run()` ever passes otherwise -- see there.

    "The original text" is a claim about the CALLER, and round 50 found
    `_mask_code()` breaking it: it had no way to be told a source and so
    passed the footnote-blanked copy it had been handed, whose definition
    lines read here as BLANK lines -- the one shape that opens a run. See
    `_mask_code()`'s own `source` paragraph for the link that deleted.
    """
    source_lines = source.split("\n")
    masked_lines = masked.split("\n")
    out: list[str] = []
    # `None` while no list is open; otherwise the content indent of the
    # deepest item seen since it opened. `indent_unknown` latches when a tab
    # makes that width uncomputable, and suspends masking rather than
    # guessing.
    list_indent: int | None = None
    indent_unknown = False
    # Whether a blockquote PARAGRAPH is open here -- round 51, and the seed
    # `_mask_quoted_run()` needs; see
    # `_continues_an_open_blockquote_paragraph()`. Tracked at this level
    # because the two shapes that get it wrong are both lines the run itself
    # does not contain: the quote opened after a LIST MARKER on the line
    # above, and a lazy continuation between two runs.
    quote_open = False
    i = 0
    while i < len(source_lines):
        line = source_lines[i]
        if _strip_one_blockquote_level(line) is not None:
            start = i
            while i < len(source_lines) and _strip_one_blockquote_level(source_lines[i]) is not None:
                i += 1
            if depth >= _MAX_BLOCKQUOTE_MASK_DEPTH:
                out.extend(masked_lines[start:i])
            else:
                out.extend(
                    _mask_quoted_run(masked_lines[start:i], source_lines[start:i], depth + 1, prev_blank=not quote_open)
                )
            quote_open = bool((_strip_one_blockquote_level(source_lines[i - 1]) or "").strip())
            # `prev_blank = False`, and the list state left ALONE -- found
            # auditing this in round 47. All three assignments used to be
            # reset here, and all three failed in the UNSAFE direction the
            # docstring above swears this rule never takes:
            #
            # - `list_indent = None`: a blockquote nested inside a list item
            #   does not end the list. Throwing the item's content indent
            #   away dropped `code_indent` from 6 back to 4, so the next
            #   4-space-indented line -- still ordinary list content in
            #   CommonMark, and rendered as such -- was blanked as an
            #   indented code block, DELETING a real, live wikilink from
            #   `extract_wikilinks()` (and a `#tag`, and the same line from
            #   `retarget_wikilinks()`, so a page move stopped rewriting
            #   it). Keeping the indent masks less, never more. Whether a
            #   document-level blockquote ought to close a list is moot for
            #   the same reason: staying "in" the list only raises the bar.
            # - `prev_blank = True`: the line after a blockquote is not
            #   preceded by a blank line, it is a CommonMark lazy paragraph
            #   continuation -- which this docstring explicitly says is
            #   "left to the outer pass". Claiming a fresh block boundary
            #   made the outer pass mask an indented lazy continuation as
            #   code, callout bodies included.
            # - `indent_unknown = False`: that latch SUSPENDS masking when
            #   a tab makes a width uncomputable, so clearing it resumed
            #   masking on exactly the widths the latch exists to protect.
            #
            # `test_a_link_the_renderer_shows_is_never_dropped_by_list_masking`
            # asserts precisely the violated property, but builds its shapes
            # from markers/gaps/indents alone -- none contains a blockquote,
            # so it passed while the invariant it names did not hold.
            prev_blank = False
            continue
        if not line.strip():
            out.append(masked_lines[i])
            prev_blank = True
            quote_open = False
            i += 1
            continue
        # A nested marker is only believed once a list is already open. At
        # document level the same indentation would BE indented code, and
        # reading `    - x` there as a list item would stop masking a block
        # the old rule masked correctly.
        marker_indent = _list_content_indent(line, nested=list_indent is not None)
        # A quote opened AFTER this line's own list markers (`1. >quote`)
        # keeps its paragraph open across the lines that follow, and a line
        # with no marker at all continues one that is already open.
        if quote_open:
            quote_open = _continues_an_open_blockquote_paragraph(line)
        if not quote_open and marker_indent is not None and marker_indent != _INDENT_UNKNOWN:
            after_markers = line[marker_indent:]
            quote_open = after_markers.startswith(">") and bool(after_markers.lstrip(">").strip())
        if marker_indent == _INDENT_UNKNOWN:
            indent_unknown = True
            list_indent = list_indent if list_indent is not None else 0
        elif marker_indent is not None:
            list_indent = marker_indent if list_indent is None else max(list_indent, marker_indent)
        elif prev_blank and not line[:1].isspace():
            # Column 0 after a blank line: a clean block boundary that
            # cannot be a continuation of anything above it.
            list_indent = None
            indent_unknown = False
        code_indent = 4 if list_indent is None else list_indent + 4
        if prev_blank and not indent_unknown and _indent_reaches(line, code_indent):
            while i < len(source_lines) and (
                not source_lines[i].strip() or _indent_reaches(source_lines[i], code_indent)
            ):
                out.append(_blank_text(masked_lines[i]))
                i += 1
            prev_blank = True
            continue
        out.append(masked_lines[i])
        prev_blank = False
        i += 1
    return "\n".join(out)


#: The opening line shape of a CommonMark LINK REFERENCE DEFINITION,
#: `BlockParser.SPECIFICATION["ref_link"]` in mistune's own spelling and
#: built from its own `LINK_LABEL` so the two cannot drift.
_REF_LINK_OPEN_RE = re.compile(r"^ {0,3}\[(?P<reflink_label>" + LINK_LABEL + r")\]:", re.M)

#: mistune's OWN `BlockParser.BLANK_LINE`, recompiled multiline so it can
#: be searched forward from an offset -- what bounds how far a definition's
#: TITLE may run (`parse_ref_link` calls `_find_next_blank_line` for the
#: same purpose).
_BLANK_LINE_SEARCH_RE = re.compile(BlockParser.BLANK_LINE.pattern, re.M)

#: mistune's own `_BLANK_TO_LINE`, plus `$`: `Markdown.parse()` appends a
#: trailing newline to every document before parsing and this module masks
#: a same-length copy of the text it was given, so end-of-text has to stand
#: in for the newline mistune would have seen there.
_REF_LINK_LINE_END_RE = re.compile(r"[ \t]*(?:\n|$)")


class _BlankLineCursor:
    """Where the next blank line at or after an offset starts, memoized for
    a strictly ASCENDING sequence of offsets. Round 51.

    `_BLANK_LINE_SEARCH_RE.search()` runs FORWARD to the next blank line,
    and a run of link reference definitions -- the ordinary way a
    reference-link list is written, with no blank line between them -- has
    none until the run ends, so asking once per definition made
    `_mask_link_reference_definitions()` O(n^2) on the hot path of BOTH
    extractors. Re-measured on this machine, `extract_tags()`: 1,000
    definitions (16,780 B) 0.330 s -> 0.023 s, 2,000 (35,780 B) 1.520 s ->
    0.040 s, 4,000 (73,780 B) 6.684 s -> 0.084 s, 8,000 (149,780 B)
    25.254 s -> 0.170 s -- clean quadratic against clean linear. Because
    `get_backlinks()`/`get_link_graph()` re-scan every page's raw content
    per request, ONE such page slows every other page in the wiki.

    The memo is sound precisely because the offsets ascend: a hit found by
    searching from an EARLIER offset is the first blank at or after that
    offset, so there is none between it and any later offset below it, and
    it is that later offset's answer too. When it is not a hit the search
    restarts past the previous answer, so the scanned ranges never overlap
    and the whole pass is one linear walk.
    """

    __slots__ = ("_found", "_text")

    def __init__(self, text: str) -> None:
        self._text = text
        self._found = -1

    def at_or_after(self, pos: int) -> int:
        if self._found < pos:
            match = _BLANK_LINE_SEARCH_RE.search(self._text, pos)
            self._found = match.start() if match else len(self._text)
        return self._found


def _link_reference_definition_end(text: str, match: re.Match[str], blanks: _BlankLineCursor) -> int | None:
    """Where the link reference definition opening at `match` ENDS, or
    `None` if `match` does not actually open one.

    A transcription of `parse_ref_link` using mistune's own
    `parse_link_href`/`parse_link_title`, minus the two things that cannot
    apply to a whole-document scan: the `state.env` bookkeeping, and the
    "may not interrupt a paragraph" check, which is the CALLER's (see
    `_mask_link_reference_definitions()`).

    `blanks` is the caller's `_BlankLineCursor` over the same `text` -- see
    there for why the blank-line search cannot be a fresh one per call.
    """
    if not unikey(match.group("reflink_label")):
        return None
    _href, href_pos = parse_link_href(text, match.end(), block=True)
    if href_pos is None:
        return None
    # The title may legally sit on the NEXT line, but never past the blank
    # line that ends the definition's own block.
    _title, title_pos = parse_link_title(text, href_pos, blanks.at_or_after(href_pos))
    if title_pos is not None:
        line_end = _REF_LINK_LINE_END_RE.match(text, title_pos)
        title_pos = line_end.end() if line_end else None
    if title_pos is not None:
        return title_pos
    line_end = _REF_LINK_LINE_END_RE.match(text, href_pos)
    return line_end.end() if line_end else None


def _opens_a_block(text: str, line_start: int) -> bool:
    """Whether a line starting at `line_start` is at a position with no
    open paragraph above it -- the document's start, after a blank line, or
    after a one-line block that cannot leave a paragraph open.

    Deliberately narrow: everything it is unsure of it calls False, and the
    one caller reads False as "leave this line alone".
    """
    if line_start == 0:
        return True
    previous_start = text.rfind("\n", 0, line_start - 1) + 1
    previous = text[previous_start : line_start - 1]
    return (
        not previous.strip()
        or _ATX_HEADING_RE.match(previous) is not None
        or _THEMATIC_BREAK_RE.match(previous) is not None
    )


def _mask_link_reference_definitions(text: str) -> str:
    """`text` with every CommonMark link reference definition blanked to
    spaces, same length. Round 50.

    mistune's `ref_link` rule consumes the whole construct into
    `state.env["ref_links"]` and emits NOTHING: a definition's destination
    and title only ever reappear inside some OTHER link's `href`/`title`
    attribute. Both extractors read the line as ordinary prose, so
    `"[intro]: #introduction"` -- the standard reference-style in-page link
    idiom, and a `#tag` by `_TAG_RE`'s reading -- put a tag no reader can
    see on `/tags/introduction` and in `get_link_graph()`'s `page_tags`,
    and a `[[Wikilink]]` written in a definition's TITLE became a
    `check_links` "missing page" for text the renderer emits nowhere.
    That is the phantom class `_mask_code()` exists for, one construct over
    from the footnote definition already masked for exactly this reason.

    Where a definition may START is the conservative half. `parse_ref_link`
    calls `state.append_paragraph()` first, so a definition may not
    interrupt a paragraph, and this pass only believes one at a position it
    can prove is a block start: the document's start, after a blank line,
    after an ATX heading or a thematic break, or immediately after another
    definition this pass just consumed. Anywhere else the line is left
    alone, which is the phantom this module already had rather than the
    deleted link it refuses to risk -- `Intro` on one line and
    `[a]: /x "[[Guide]] title"` on the next really does render that
    `[[Guide]]` as a live link.
    """
    if "]:" not in text:
        return text
    spans: list[tuple[int, int]] = []
    block_start = 0
    blanks = _BlankLineCursor(text)
    for match in _REF_LINK_OPEN_RE.finditer(text):
        if match.start() < block_start:
            continue
        if match.start() != 0 and match.start() != block_start and not _opens_a_block(text, match.start()):
            continue
        # A FOOTNOTE definition is not one of these -- round 51. `[^key]:`
        # satisfies `_REF_LINK_OPEN_RE` exactly (`[` + the label `^key` +
        # `]:`), and when the body also parses as a link destination the
        # whole definition was blanked. mistune registers `ref_footnote`
        # AHEAD of `ref_link` in the document's block rules, so the line is
        # a footnote, its text is rendered live in `<section
        # class="footnotes">`, and `extract_tags()` -- the one caller with
        # no footnote mask underneath this pass -- lost every tag in it:
        # `'[^1]: https://example.com "the #android guide"\n\nsee[^1]\n'`
        # renders `#android` as a live tag chip and returned `set()`.
        # Leaving the line alone hands it to
        # `_mask_hidden_content_in_footnote_definitions()`, which is what
        # already decides whether a definition's text reaches the page.
        if _REF_FOOTNOTE_RE.match(text, match.start()) is not None:
            continue
        end = _link_reference_definition_end(text, match, blanks)
        if end is None:
            continue
        spans.append((match.start(), end))
        block_start = end
    if not spans:
        return text
    out: list[str] = []
    prev = 0
    for start, end in spans:
        out.append(text[prev:start])
        out.append(_blank_text(text[start:end]))
        prev = end
    out.append(text[prev:])
    return "".join(out)


def _mask_footnote_definitions(text: str) -> str:
    """Returns a copy of `text`, the SAME length, with every footnote
    DEFINITION's own span (`_REF_FOOTNOTE_RE`, see that pattern's own
    module-level comment for the full round-44 finding this fixes)
    replaced by spaces -- every embedded newline is preserved as a real
    newline (not blanked), everything else in the matched span becomes a
    space.

    Blanking with SAME-LENGTH filler, not deleting the span outright, is
    deliberate: `_scan_range()` (below) indexes DIRECTLY into whatever
    text it's given via absolute character offsets (`m.start()`,
    backslash-parity lookbehind, chunk `(start, end)` bounds computed
    from `_split_into_scan_chunks()` against the REAL, unmasked text) --
    deleting the span outright would shift every LATER position, breaking
    all of that index math throughout the rest of this module. A
    same-length, space-filled replacement keeps every OTHER character's
    own position completely unchanged, so this can be swapped in for
    `_scan_range()`'s own scanning WITHOUT touching `_split_into_scan_chunks()`
    (which continues to compute chunk boundaries from the REAL text) or
    any of `_scan_range()`'s own offset-based logic at all.

    Spaces specifically (not some other filler) because `_WIKILINK_RE`'s
    own `target`/`heading`/`display` character classes already tolerate
    both spaces and embedded newlines (confirmed directly: an ordinary
    multi-line wikilink target like `"Target Page\\nName"` already
    matches fine with no footnote line involved at all) -- so a
    real link spanning a blanked footnote span can still match across it,
    the whole point of this fix -- while a space can never itself
    accidentally form a NEW trigger character (`[`/`%`/`$`) for any of
    `_WIKILINK_RE`/`_COMMENT_RE`/`_MATH_RE`, so blanking never fabricates
    a phantom match either.

    Known, accepted imprecision (documented, not silently swept under the
    rug, matching this module's own established pattern for narrower
    gaps elsewhere): the extracted `target`/`heading`/`display` STRING
    VALUE for a match spanning a blanked footnote span will contain the
    blanked (space-filled) region verbatim, e.g. `"Target Page\\n    ...
    \\nName"` -- NOT mistune's own fully-spliced-out `"Target Page\\nName"`
    with the footnote text truly absent. Getting a byte-for-byte-identical
    target string would require remapping match positions across a
    genuinely shortened/reconstructed text, a meaningfully larger change
    to this already heightened-scrutiny module for a narrow edge case
    (a wikilink target specifically spanning a footnote DEFINITION line,
    itself already an unusual document shape) -- this fix's own priority
    is closing the FAR more consequential bug (a real, live link silently
    vanishing from backlinks/the link graph entirely), not perfecting the
    extracted string's exact whitespace shape in this one narrow case.

    This is the SURROUNDING PARAGRAPH's view of a definition and only that.
    The blanked text is not absent content -- it is a separate block mistune
    renders in the page's own footnotes section -- so both of the extractors
    that consume this scan re-read those same spans afterwards:
    `_mask_hidden_content_in_footnote_definitions()` below for tags, and
    `_scan_footnote_definitions()` for wikilinks/embeds. Blanking here and
    scanning there is deliberate: a mask narrow enough for the definition's
    own text reopens round 44 for the paragraph's.

    `"[^" not in text` fast bail-out: the overwhelming majority of pages
    contain no footnote syntax at all, and `_REF_FOOTNOTE_RE`'s own
    nested-quantifier shape (`_FOOTNOTE_LABEL`'s `{1,500}` on an
    alternation, plus the outer continuation-line repetition) is
    non-trivial -- skipping straight past it whenever the cheap literal
    substring `"[^"` (present in every real footnote definition's own
    `[^key]:` marker) isn't even in the text at all avoids running it on
    every single page/chunk this module ever scans, the overwhelming
    common case having nothing to do with footnotes at all.
    """
    if "[^" not in text:
        return text

    def _blank(m: re.Match[str]) -> str:
        return "".join(ch if ch == "\n" else " " for ch in m.group(0))

    return _REF_FOOTNOTE_RE.sub(_blank, text)


def _footnote_definition_spans(text: str) -> list[tuple[int, int]]:
    """The `(start, end)` offsets of every footnote DEFINITION in `text` --
    the same `_REF_FOOTNOTE_RE` matches `_mask_footnote_definitions()`
    above blanks, handed back as spans instead of a masked copy. Shares
    that function's `"[^" not in text` bail-out, for the same reason.
    """
    if "[^" not in text:
        return []
    return [m.span() for m in _REF_FOOTNOTE_RE.finditer(text)]


def _footnote_definition_is_standalone(text: str, start: int, previous_end: int) -> bool:
    """Whether the definition at `start` is one mistune's `ref_footnote`
    BLOCK rule really claims -- round 49, the guard on
    `_footnote_definitions_that_render()` below.

    `_REF_FOOTNOTE_RE` over-matches on purpose: it is a line shape, and
    `_mask_footnote_definitions()` only ever has to be at least as wide as
    the real rule because `_scan_footnote_definitions()` scans the same
    region straight back in. That cancellation is what makes the
    over-match harmless -- and it is exactly what a filter on the second
    pass would break, because mistune's rule is registered on the
    DOCUMENT's block parser and is not among a blockquote's or a list
    item's own rules. Measured, all three of `"1. item [[Eta]]\\n[^1]: def
    [[Iota]]\\n"`, `"> quote\\n[^1]: def [[Iota]]\\n"` and `"> [!note] T\\n
    [^1]: def [[Iota]]\\n"` render `Iota` as a live wikilink, because the
    line is ordinary continuation text inside the item, the quote or the
    callout body.

    So the "renders nothing" conclusion is only drawn for a definition at
    COLUMN 0 that opens its own block: the document's start, a blank line,
    or the definition immediately before it. Everything else keeps the
    round-47 behaviour -- a phantom at worst, never a dropped link.
    """
    if text[start : start + 1] != "[":
        # A `footnote_lead` of one to four spaces. mistune's own rule
        # tolerates it, but so does a list item's content indent, and there
        # the line is not a definition at all.
        return False
    if start in {0, previous_end}:
        return True
    # `str.endswith(..., 0, start)`, not `text[:start].endswith(...)`: the
    # slice copies the whole prefix, which is O(n) per definition and turns
    # `test_extract_tags_does_not_quadratically_blow_up_on_many_footnotes`
    # red.
    return text.endswith("\n\n", 0, start) or (start == 1 and text[0] == "\n")


def _footnote_definitions_that_render(text: str, scanned: str) -> list[tuple[int, int]]:
    """The subset of `_footnote_definition_spans(text)` the page actually
    RENDERS -- round 49.

    Both footnote passes in this module rest on the same premise, stated in
    `_scan_footnote_definitions()`'s own docstring: "the definition's own
    text is not gone: it is a separate block, re-parsed and rendered in the
    page's `<section class="footnotes">`". That is true only of a
    definition some inline `[^key]` REFERENCES. mistune's footnotes plugin
    emits the section from `state.env["footnotes"]`, which only
    `parse_inline_footnote` ever appends to (and only for a key that has a
    definition) -- so an UNREFERENCED definition is stashed in
    `ref_footnotes`, spliced out of its paragraph, and never rendered at
    all. Measured: `render_page_html("[^1]: note [[Kappa]] #kt\\n", [])` is
    the EMPTY STRING, while both extractors reported the link and the tag,
    putting an edge in `/graph`, a backlink on `Kappa` and an entry in
    `/tags/kt` for a page that renders literally nothing.

    `scanned` must be the SAME copy `_scan_real_content()`'s main pass
    scans -- code-masked, and with every `_REF_FOOTNOTE_RE` line shape
    blanked. A reference is an INLINE match, so `` `[^1]` `` in backticks
    is not one, and the definitions have to be blanked or a definition's
    own leading `[^1]:` marker passes as a reference to itself. (This
    paragraph spelled the composition out as
    `_mask_code(_mask_footnote_definitions(text), chunks)` until round 50
    put a third mask, `_mask_link_reference_definitions()`, between the
    two on the `_scan_real_content()` side; what the two call sites owe
    this function is the property, not one spelling of the pipeline.) Both
    hand over that one shape on purpose: `extract_tags()`'s side used to pass its plain
    `_mask_code(body)` copy, where a definition body containing a fence
    opener (`  ~~~`) blanks the rest of the document, so the two passes
    disagreed about whether a reference existed and one of them DELETED a
    tag the footnotes section really renders.

    Keys go through mistune's own `unikey`, which is what both
    `parse_ref_footnote` and `parse_inline_footnote` compare with. Duplicate
    definitions of one key follow that plugin too: the FIRST wins
    (`if key not in ref`), so a later copy renders nowhere.
    """
    if "[^" not in text:
        return []
    # Standalone-ness is decided FIRST, for every definition, because the
    # reference scan below depends on it -- round 50, and both halves of
    # this were wrong.
    #
    # `previous_end = end if standalone else -1`: "immediately after another
    # definition" is only a block start if that other one was a definition
    # at all. Chaining off a NON-standalone match let standalone-ness
    # propagate into a list item, and `"1.\n[^a]: \n[^1]: [[a]]"` -- whose
    # `[[a]]` mistune renders as a live link inside the `<li>` -- came back
    # from `extract_wikilinks()` empty.
    spans = [(m.span(), unikey(m.group("footnote_key"))) for m in _REF_FOOTNOTE_RE.finditer(text)]
    standalone_flags: list[bool] = []
    previous_end = -1
    for (start, end), _key in spans:
        standalone = _footnote_definition_is_standalone(text, start, previous_end)
        standalone_flags.append(standalone)
        previous_end = end if standalone else -1
    referenced = {
        unikey(m.group("footnote_key")) for m in _INLINE_FOOTNOTE_RE.finditer(_mask_footnote_definitions(scanned))
    }
    # A NON-standalone match is inline content, and its own leading
    # `[^key]` is then a real inline REFERENCE that mistune parses -- but
    # `scanned` has every `_REF_FOOTNOTE_RE` line shape blanked (that mask
    # is the surrounding paragraph's view and deliberately over-matches),
    # so the scan above cannot see it. Round 49 taught the standalone check
    # about a definition inside a list item, a quote or a callout body and
    # did not teach this scan: the earlier, real definition of that key was
    # then judged unreferenced and BLANKED, deleting a wikilink the
    # footnotes section renders live (`"[^1]: [[Gamma]]\n- i\n[^1]: x"`).
    # Read from `text`, so a `[^1]` in code inside such a span can
    # over-count a reference -- which keeps a definition, the phantom
    # direction, never a deletion.
    for ((start, end), _key), standalone in zip(spans, standalone_flags, strict=True):
        if not standalone:
            referenced |= {unikey(m.group("footnote_key")) for m in _INLINE_FOOTNOTE_RE.finditer(text, start, end)}
    rendered: list[tuple[int, int]] = []
    # Only a STANDALONE definition can claim a key: a non-standalone line is
    # not a definition, so letting it into `seen` would mark the real
    # definition below it a duplicate and blank that instead.
    seen: set[str] = set()
    for ((start, end), key), standalone in zip(spans, standalone_flags, strict=True):
        if not standalone:
            rendered.append((start, end))
            continue
        duplicate = key in seen
        seen.add(key)
        if key in referenced and not duplicate:
            rendered.append((start, end))
    return rendered


def _mask_hidden_content_in_footnote_definitions(body_scanned: str, body: str) -> str:
    """Blanks, inside each footnote DEFINITION of `body_scanned`, whatever
    a scan of that definition's own text says is not real content -- its
    `%%comment%%` and math spans, and its wikilink spans. Same length.

    Found auditing this in round 47. `extract_tags()` resolves comments and
    math through `_scan_real_content()`, which works on a
    footnote-MASKED copy: inside a definition every character is already a
    space there, so no comment or math span is ever RECOGNIZED in one, and
    the whole definition comes back as a single ordinary "text" run. The
    tag sweep then re-scans the copy that still HAS the definition's text,
    and reads a `#tag` straight out of a `%%...%%` comment the renderer
    deletes -- `/tags/<tag>` listing a page on which the tag appears
    nowhere. Blanking those spans here is what makes the two views agree
    again on the one region where they differ.

    Not fixed by simply handing `extract_tags()` the footnote-masked copy:
    a footnote definition's own text IS rendered, live, in the
    `<section class="footnotes">` at the bottom of the page, so a plain
    `#tag` in one is real and must keep being found
    (`test_extract_tags_a_hashtag_inside_a_footnote_definition_is_still_found`).
    The definition is masked for the OTHER pass because mistune splices it
    out of the surrounding paragraph (see `_REF_FOOTNOTE_RE`'s own
    comment); it is a separate block, not absent content, and this scans
    it as one.

    Definition spans are taken from `body` -- the un-code-masked text
    `_scan_real_content()` itself derives them from -- while the scanning
    and the blanking happen on `body_scanned`, so both passes agree about
    which regions are definitions.

    Each span is INTERSECTED with `_split_into_scan_chunks(body)`, not
    scanned whole -- found auditing this in round 48, and it is the detail
    the round-47 twin `_scan_footnote_definitions()` already documents as
    load-bearing while this one did without. A definition's own span can
    contain a blank line (`_REF_FOOTNOTE_RE`'s continuation part allows
    `\\n+`) and mistune block-parses that text, so a `%%` or a `[[` can no
    more pair across a blank line inside a definition than anywhere else --
    but `_COMMENT_RE` is DOTALL and `_WIKILINK_RE`'s classes admit `\\n`, so
    an unbounded scan of the span invented a span the renderer never forms
    and then blanked everything inside it. Where the link pass's error
    direction is a phantom, this one's is a DELETION: measured on
    `"ref[^1]\\n\\n[^1]: note %%draft\\n\\n revisit #realtag later%% done\\n"`,
    the renderer draws a live `<a class="wikitag">` in the footnotes
    section and `extract_tags()` returned nothing at all. The two round-47
    passes disagreed with each other about the same span -- `_scan_range`
    over the same region, one of them chunk-bounded and one not.
    """
    spans = _footnote_definition_spans(body)
    if not spans:
        return body_scanned
    # ALL definitions, then the ones that RENDER -- round 49. The link pass
    # can simply skip an unreferenced definition; this one cannot, because
    # its job is the opposite: `extract_tags()`'s sweep reads the copy that
    # still HAS the definition's text, so an unreferenced one has to be
    # blanked WHOLESALE here or `/tags/kt` lists a page whose only content
    # renders as nothing at all.
    chunks = _split_into_scan_chunks(body)
    rendered = set(_footnote_definitions_that_render(body, _mask_code(_mask_footnote_definitions(body), chunks)))
    out: list[str] = []
    prev = 0
    # A MERGE-JOIN over the two ascending, non-overlapping lists, the same
    # shape (and for the same reason) as `_scan_footnote_definitions()`'s:
    # the nested form is quadratic on the document
    # `test_extract_tags_does_not_quadratically_blow_up_on_many_footnotes`
    # exists to catch.
    next_chunk = 0
    for start, end in spans:
        out.append(body_scanned[prev:start])
        cursor = start
        if (start, end) not in rendered:
            out.append(_blank_text(body_scanned[start:end]))
            prev = end
            continue
        # A chunk can straddle two definitions, so only advance past the
        # ones that end at or before this span begins.
        while next_chunk < len(chunks) and chunks[next_chunk][1] <= start:
            next_chunk += 1
        index = next_chunk
        while index < len(chunks) and chunks[index][0] < end:
            lo, hi = max(start, chunks[index][0]), min(end, chunks[index][1])
            index += 1
            if lo >= hi:
                continue
            for item in _scan_range(body_scanned, lo, hi):
                # Only a "text" item is real, scannable content; everything
                # else in the span is either a consumed comment/math span
                # (no item at all, so it shows up as a GAP between items)
                # or a wikilink match, whose interior is link syntax rather
                # than tag-bearing prose -- exactly what the main pass
                # excludes from `extract_tags()`'s sweep everywhere else.
                if item[0] != "text":
                    continue
                _kind, item_start, item_end = item
                out.append(_blank_text(body_scanned[cursor:item_start]))
                out.append(body_scanned[item_start:item_end])
                cursor = item_end
        out.append(_blank_text(body_scanned[cursor:end]))
        prev = end
    out.append(body_scanned[prev:])
    return "".join(out)


def _scan_real_content(text: str) -> list[tuple]:
    """Single left-to-right scan of `text` resolving `%%...%%` comments
    against `[[...]]`/`![[...]]` wikilink/embed matches (`_WIKILINK_RE`)
    using the SAME "leftmost trigger wins" precedence mistune's own inline
    scanner uses -- see `extract_wikilinks()`/`extract_tags()`'s own
    docstrings for why this replaced a blind, order-blind "strip every
    `%%...%%` span globally, THEN scan for `[[...]]`/`#tag`" approach
    (round 27) that diverges from the real renderer whenever a comment
    lands adjacent to, or inside, a wikilink target (whose own character
    class already tolerates `%` -- see `_WIKILINK_RE`'s `target` group) or
    a tag (whose narrower character class does not, so a mid-tag comment
    simply truncates the regex match early instead of ever being
    recognized as a comment there) -- found auditing this in round 28.

    mistune scans left-to-right; at each position it tries every
    registered inline rule and the one whose TRIGGER CHARACTER occurs
    earliest wins that span, consuming text via its own regex before the
    scan continues past it -- rules whose own trigger would otherwise fall
    INSIDE an already-claimed span never get a chance to fire there. This
    mirrors that exactly for markup.py's two relevant constructs:
    - `%%[[SecretPage]]%%`: `%` (the comment's trigger) occurs before `[`
      (the wikilink's trigger), so the comment rule wins first and
      consumes the WHOLE span -- `[[SecretPage]]` is never separately
      recognized as a wikilink (the round-26/27 motivating fix).
    - `[[Ta%%c%%rget]]`: `[` occurs before the embedded `%%`, so the
      wikilink rule wins FIRST and its own regex (target class already
      allows `%`) greedily consumes the entire `Ta%%c%%rget` as literal
      target text -- the embedded `%%c%%` is never separately recognized
      as a comment, exactly like real rendering (an unresolved link to
      the literal page "Ta%%c%%rget", not a resolved link to "Target").

    Also honors CommonMark backslash-escaping of a wikilink's own `[`/a
    comment's own `%` trigger -- found auditing this in round 29:
    mistune's built-in `escape` inline rule (registered ahead of every
    rule this project adds) can consume a leading backslash together with
    the very next character as a literal, two-character span BEFORE the
    wikilink/comment rules ever get a chance to fire at that position, the
    same backslash-PARITY mechanism this module already modeled for the
    embed `!` marker specifically (round 23) but never extended to the
    wikilink's own `[[` or the comment's own `%%`:
    - `\\[[Target]]` (an ODD backslash count before the non-embed `[[`):
      mistune's escape rule consumes `\\[`, leaving a single, unpaired `[`
      -- the wikilink rule can never match there, so the whole thing
      renders as literal `[[Target]]` text, not a link. Handled by
      demoting such a match to a `("text", start, end)` item instead of
      `("link", m)`.
    - `\\%%[[Target]]%%` (an ODD backslash count before the `%%` that
      would otherwise open a comment): the escape consumes `\\%`, so the
      SECOND `%` never gets to pair with a first one at all -- no comment
      ever opens, and `[[Target]]` right after is a REAL, live wikilink.
      Handled by recursing into the match's own interior (starting right
      after the one escaped `%`, which becomes a literal-text item on its
      own) -- bounded by the match's own span, so this can only ever
      recurse as many times as REAL, well-formed `%%...%%`-shaped spans
      genuinely nest in the input, not once per scanned character (unlike
      the O(n^2) two-independent-searches bug an earlier version of this
      fix introduced and fixed within round 28 itself -- see `_SCAN_RE`'s
      own comment).

    Both of those examples now reach this scan already resolved, and this
    paragraph used to read as if they did not -- corrected in round 47.
    `_mask_code()` blanks every escape PAIR before the scan runs (round
    45's `_ESCAPE_RE`, and `[`, `%`, `$` and `!` are all in its class), so
    for `\\[[Target]]`/`\\%%[[Target]]%%` the trigger is gone by the time
    `_SCAN_RE` looks, and the branches below produce nothing because there
    is nothing left to demote or recurse into. They give the identical
    answers either way (pinned by the round-29 tests), and they are still
    LIVE, not dead: `_mask_escapes()` deliberately leaves an escape a
    WIKILINK claims alone (mistune's leftmost rule -- see there), so an
    escaped `%%`/`$` trigger sitting inside a wikilink's own span reaches
    the scan intact and is decided here.

    Returns a list of items, each either `("text", start, end)` -- a run
    of real (non-comment, non-wikilink, non-escaped-away) text, using
    ORIGINAL `text` offsets throughout (never a mutated/re-indexed copy,
    so callers can still slice/lookbehind against the real source) -- or
    `("link", m)` -- a real `_WIKILINK_RE` match object; its own span
    (embed marker, target, heading, display, and any literal `%` within
    them) is real content mistune actually renders as a live
    wikilink/embed token, never further reinterpreted as containing a
    nested comment.

    Delegates to `_scan_range()` once per `_split_into_scan_chunks()`
    chunk, not once over the WHOLE of `text` -- found auditing this in
    round 33: mistune's inline parser only ever runs once per BLOCK, so a
    `[[`/`%%`/`$` span can never survive a blank line, ATX heading, list
    item, or blockquote boundary in the real renderer, but a single
    unbounded scan over the whole body let exactly that happen (see
    `_split_into_scan_chunks()`'s own docstring for the full failure
    chain in both directions -- phantom cross-block links/tags, and real,
    rendered tags/links silently dropped underneath a comment/math span
    that never actually completes within one block). Each chunk is
    scanned independently, but still against effectively-ORIGINAL `text`
    offsets (`_scan_range`'s own `pos`/`endpos` bounding, not a substring
    copy), so the returned items compose exactly like a single-pass scan
    would.

    Chunk BOUNDARIES (`_split_into_scan_chunks(text)`) are computed from
    the REAL, unmodified `text` -- but `_scan_range()` itself is called
    against `_mask_footnote_definitions(text)` instead, a SAME-LENGTH
    (so every offset stays valid) copy with footnote-definition spans
    blanked to spaces -- see that function's own docstring for the
    round-44 finding this closes (a footnote-definition line's own raw
    `[^1]:` text, left un-blanked, breaks `_WIKILINK_RE`'s target match
    for a real, live wikilink that spans across it, even though mistune's
    real renderer splices that line out entirely and never sees it as
    part of the link's own text at all). `_mask_link_reference_definitions()`
    joins it there as of round 50 -- another construct mistune consumes and
    renders nothing at all for, and one that needs no second pass for
    exactly the reason the footnote definition does. Computed ONCE here,
    not once per
    chunk -- `_REF_FOOTNOTE_RE` only needs a single pass over the whole
    document, same "precompute once outside the loop" discipline this
    module already applies elsewhere (e.g. `_split_into_scan_chunks()`'s
    own `has_closer_at_or_after` math-block lookahead).

    That mask is the SURROUNDING PARAGRAPH's view of a definition, and the
    definition's own text is a separate, live block underneath it -- so
    those spans are scanned a second time by `_scan_footnote_definitions()`
    below, whose items are merged into the same list and re-sorted into
    document order. See there for the round-47 finding (a wikilink inside a
    footnote definition rendered as a live link and appeared in no graph at
    all) and for why the answer is a second pass rather than a narrower
    mask.
    """
    items: list[tuple] = []
    # Line endings first, so every block boundary below is decided on the
    # same LF-only text mistune parses -- `_crlf_canonical()` is length-
    # preserving, so the offsets in the items returned from here stay
    # valid against the caller's own original string.
    text = _crlf_canonical(text)
    # Computed ONCE and handed to `_mask_code` as well -- it needs the same
    # boundaries to confine each code-span search to a single block, and it
    # cannot derive them itself here because the copy it receives has
    # footnote definitions already blanked (see its own `chunks` docstring).
    chunks = _split_into_scan_chunks(text)
    # `_mask_link_reference_definitions()` too, as of round 50 -- a
    # construct mistune consumes and renders NOTHING for, exactly like the
    # unreferenced footnote definition beside it, and needing no second
    # pass for the same reason that one does need one.
    masked_text = _mask_code(_mask_link_reference_definitions(_mask_footnote_definitions(text)), chunks, source=text)
    for start, end in chunks:
        items.extend(_scan_chunk(masked_text, start, end))
    # `_footnote_definitions_that_render`, not every definition -- round 49,
    # see there: an UNREFERENCED definition renders nowhere on the page, so
    # scanning it fabricates the phantom link this second pass exists to
    # stop fabricating everywhere else.
    spans = _footnote_definitions_that_render(text, masked_text)
    if not spans:
        return items
    items.extend(_scan_footnote_definitions(text, chunks, spans))
    # The two passes are interleaved by position, not concatenated: a
    # definition-interior item can start BEFORE a later item of its own
    # chunk. `retarget_wikilinks()` applies its edits in `reversed()` order
    # and therefore needs them ascending -- without this sort it rewrites a
    # definition-interior link at an offset already invalidated by a later
    # edit, corrupting the page (measured in round 47:
    # `'[^1]: see [[Old]] end\n\nref[^1] and [[Old]] here\n'` came back as
    # `'... ref[^1] aNew Page[[Old]] here\n'`). It also restores the
    # document order `extract_wikilinks()` documents as "a single
    # left-to-right scan", which is what this function claims to be.
    items.sort(key=_item_start)
    return items


#: An ordinary markdown link, `[label](dest "title")`. The label allows two
#: levels of nested brackets (`[a [[b]] c](d)`) and the bare destination one level of parentheses;
#: possessive/bounded repeats keep a run of unclosed `[` or `(` linear.
_MARKDOWN_LINK_RE = re.compile(
    r"(?P<image>!)?\[(?:[^\[\]]|\[(?:[^\[\]]|\[[^\[\]]*+\])*+\])*+\]"
    r"\([ \t]*(?:<(?P<angle>[^<>\n]{0,1000})>|(?P<bare>(?:[^\s()<>]|\([^\s()<>]{0,200}\)){1,1000}+))"
    r"(?:\s+(?:\"[^\"]*\"|'[^']*'))?\s*\)",
)


def _scan_chunk(text: str, start: int, end: int) -> list[tuple]:
    """`_scan_range()` plus a `("mdlink", m)` item per markdown link.

    A link counts only if its opening bracket lies in a text run: one opened
    inside a wikilink, comment or math span was consumed by that construct.
    The text runs themselves are left whole, so `extract_tags()` sees the same
    stream as before.

    Reference-style links (`[label][ref]`) render as wiki links but are not
    collected here, so they are missing from backlinks and the graph.
    """
    items = _scan_range(text, start, end)
    runs = [item for item in items if item[0] == "text"]
    run = 0
    for m in _MARKDOWN_LINK_RE.finditer(text, start, end):
        while run < len(runs) and runs[run][2] <= m.start():
            run += 1
        if run < len(runs) and runs[run][1] <= m.start() and m.group("image") is None:
            items.append(("mdlink", m))
    items.sort(key=_item_start)
    return items


def _item_start(item: tuple) -> int:
    """The ORIGINAL-text offset an item begins at, whichever kind it is --
    a `("text", start, end)` run carries it directly, a `("link", m)` item
    inside its match object.
    """
    return item[1] if item[0] == "text" else item[1].start()


def _scan_footnote_definitions(text: str, chunks: list[tuple[int, int]], spans: list[tuple[int, int]]) -> list[tuple]:
    """The `("link", m)` items inside footnote DEFINITIONS -- the one region
    `_scan_real_content()`'s main pass above deliberately cannot see.

    Found auditing this in round 47. `_mask_footnote_definitions()` blanks a
    definition's whole span because the SURROUNDING paragraph is what the
    main pass is scanning and mistune splices the definition line out of it
    (round 44, see there). But the definition's own text is not gone: it is
    a separate block, re-parsed and rendered in the page's
    `<section class="footnotes">`, so `ref[^1]` ... `[^1]: note [[Kappa]]`
    draws a live `<a class="wikilink">` while `extract_wikilinks()`
    returned nothing -- the link missing from backlinks, the graph, and
    `move_page`'s rewrite, with no red link anywhere to notice. The
    `ref[^1]` half of that sentence was missing until round 49, and it is
    the whole of the premise: an UNREFERENCED definition renders NOTHING,
    so this pass reported a link and a tag for a page whose entire output
    is the empty string. `spans` is filtered by
    `_footnote_definitions_that_render()` now, which is where that
    lives. `extract_tags()` had the same gap
    and closed it from the other side (round 47's
    `_mask_hidden_content_in_footnote_definitions()`, which scans exactly
    these spans), so the two extractors also disagreed with each other.

    Scanning the region a SECOND time, rather than narrowing the mask, is
    what keeps both truths: the definition's characters must be absent for
    the paragraph's scan and present for its own. Weakening the mask to
    serve both is what would reopen round 44 -- verified: masking only the
    `[^key]:` marker lets `_WIKILINK_RE` match `[[A\\n       b]]` across a
    paragraph/definition block boundary the renderer never crosses.

    Three details are load-bearing, each measured against the renderer:

    - Spans come from the RAW `text` (the same `_REF_FOOTNOTE_RE` matches
      the mask blanks), so the two passes cover exactly complementary
      regions. Deriving them from the code-masked copy instead fabricates
      definitions: `` `a`[^1]: see [[Old]] here `` is an ordinary paragraph
      to mistune (the line does not start with `[^`), but blanking the code
      span makes it look like a definition and the link is then counted
      twice.
    - Each span is INTERSECTED with `chunks`, not scanned whole. A
      definition's own span can contain a blank line (`_REF_FOOTNOTE_RE`'s
      continuation part allows `\\n+`), and mistune block-parses that text,
      so a `[[` can no more cross a blank line inside a definition than
      anywhere else. Measured: `[^1]: a [[Kap\\n\\n more Kappa]] x` renders
      NO link, and an unbounded scan of the span invents one.
    - `("link", m)` items only. A definition's text runs are already
      covered by the main pass (the blanked span comes back as one ordinary
      text run) and `extract_tags()` re-scans them through
      `_mask_hidden_content_in_footnote_definitions()`, so dropping them
      here leaves that extractor's item stream byte-identical rather than
      handing it the same prose twice.

    `_mask_code(text, chunks)` -- the un-footnote-masked copy, same
    boundaries the main pass already computed -- is what keeps a code span,
    a `%%comment%%`, a `$math$` span or a fenced/indented definition inside
    one dead, all confirmed to agree with the renderer. The walk over
    `chunks` x `spans` is a MERGE-JOIN rather than a nested loop: both are
    ascending and non-overlapping, and the nested form is quadratic on the
    document shape `test_extract_tags_does_not_quadratically_blow_up_on_
    many_footnotes` exists to catch.
    """
    definition_text = _mask_code(text, chunks)
    items: list[tuple] = []
    next_span = 0
    for start, end in chunks:
        # A span can straddle two chunks, so only advance past the ones
        # that end at or before this chunk begins -- never past one this
        # chunk still overlaps.
        while next_span < len(spans) and spans[next_span][1] <= start:
            next_span += 1
        index = next_span
        while index < len(spans) and spans[index][0] < end:
            lo, hi = max(start, spans[index][0]), min(end, spans[index][1])
            if lo < hi:
                items.extend(item for item in _scan_chunk(definition_text, lo, hi) if item[0] != "text")
            index += 1
    return items


def _math_match_effective_end(text: str, m: re.Match[str], endpos: int) -> int:
    """Round-41 fix, factored out of `_scan_range()` below to keep that
    function's own branch count under this module's complexity budget --
    see `_MATH_BLOCK_CLOSE_SEARCH_RE`'s own (module-level) comment for the
    full finding this closes. Returns `m.end()` unchanged for every match
    EXCEPT a genuine multi-line `$$` BLOCK math opener (the physical line
    `m.start()` sits on is -- by itself -- a `_MATH_BLOCK_OPEN_RE` block
    opener, not `$$...$$` sharing a line with other content), where it
    independently re-derives the REAL, later, column-0 closing `$$`'s
    position instead of trusting `_MATH_RE`'s own match end, which can
    stop short at an earlier, leading-spaced FAKE closer that mistune's
    real block math parser doesn't treat as closing anything.
    """
    if m.group("display_math_text") is None:
        return m.end()
    line_start = text.rfind("\n", 0, m.start()) + 1
    line_end = text.find("\n", m.start())
    if line_end == -1 or line_end > endpos:
        line_end = endpos
    if not _MATH_BLOCK_OPEN_RE.match(text[line_start:line_end]):
        return m.end()
    real_close = _MATH_BLOCK_CLOSE_SEARCH_RE.search(text, line_end, endpos)
    if real_close is None:
        return m.end()
    return max(m.end(), real_close.end())


def _scan_range(text: str, pos: int, endpos: int) -> list[tuple]:
    """`_scan_real_content()`'s actual implementation -- factored out so it
    can recurse into the interior of an escaped comment-opener's own match
    span (see that function's own docstring) using `pos`/`endpos` bounds
    on the SAME original `text` string, rather than a substring copy --
    match offsets from a bounded `finditer(text, pos, endpos)` call are
    already relative to `text` itself, so no offset-shifting bookkeeping
    is needed to merge a recursive call's results back into the caller's
    own item list.
    """
    items: list[tuple] = []
    cursor = pos
    for m in _SCAN_RE.finditer(text, pos, endpos):
        if m.start() < cursor:
            continue  # already covered by a recursive call issued below
        if m.start() > cursor:
            items.append(("text", cursor, m.start()))
        preceding_backslashes = 0
        while m.start() - preceding_backslashes - 1 >= 0 and text[m.start() - preceding_backslashes - 1] == "\\":
            preceding_backslashes += 1
        escaped = preceding_backslashes % 2 == 1
        # Which of the four `_SCAN_RE` alternatives matched, by which of
        # their (mutually exclusive, uniquely-named) groups is non-`None`
        # -- `_MATH_RE`'s three inline forms (plain `$...$`, backtick-
        # quoted `` $`...`$ ``, and `$$...$$`) share this one dispatch
        # branch since all three mean the identical thing here: an opaque
        # math span with no live wikilink/tag possible inside it. A
        # `%%comment%%` and an `_INLINE_HTML_RE` token (round 48) share the
        # LAST branch below for the same reason -- neither defines a group,
        # and both are spans mistune consumes whole.
        is_math = (
            m.group("display_math_text") is not None
            or m.group("backtick_math_marker") is not None
            or m.group("math_text") is not None
        )
        # `effective_end` overrides `m.end()` (used below, for the
        # unescaped-math "consumed, no item" branch's `cursor` advance)
        # ONLY for a genuine multi-line `$$` BLOCK math opener -- see
        # `_math_match_effective_end()`'s own docstring, and
        # `_MATH_BLOCK_CLOSE_SEARCH_RE`'s module-level comment, for the
        # round-41 finding this fixes.
        effective_end = _math_match_effective_end(text, m, endpos)
        if m.group("target") is not None:
            # The wikilink/embed alternative matched. An escaped `!` (odd
            # backslash count) does NOT disqualify the match -- per round
            # 20/23, `\![[Target]]` is a real, live, non-embed link (the
            # escaped `!` renders as literal text, and `[[Target]]`
            # immediately after is untouched) -- only an escaped `[[`
            # trigger on a match with NO embed marker at all disqualifies it.
            if m.group("embed") is None and escaped:
                items.append(("text", m.start(), m.end()))
            else:
                items.append(("link", m))
        elif not escaped:
            pass  # a real, unescaped comment or math span -- consumed, no item.
        elif is_math:
            # The math trigger's own leading "$" (or "$$") is escaped -- it
            # never actually opens as math (confirmed directly against the
            # real renderer: `\$[[Target]]$` renders as literal `$`, then a
            # live `<a>` for `[[Target]]`, then a second literal `$` --
            # round 32's finding). The one escaped "$" renders as a literal
            # character; recurse into the rest of this match's own span
            # (starting right after it, through the position mistune's own
            # scanner would have closed the math at) for whatever REAL
            # content -- typically a live wikilink or tag -- is actually
            # there, same mechanism as the escaped-comment branch below.
            items.append(("text", m.start(), m.start() + 1))
            items.extend(_scan_range(text, m.start() + 1, m.end()))
        else:
            # The comment's own opening "%%" (or an inline-HTML token's own
            # opening "<") is escaped -- it never actually forms. The one
            # escaped character renders as a literal; recurse into the rest
            # of this match's own span (starting right after it) for
            # whatever REAL content -- typically a live wikilink --
            # mistune's own scanner would resume finding there, the same as
            # at any other text position.
            items.append(("text", m.start(), m.start() + 1))
            items.extend(_scan_range(text, m.start() + 1, m.end()))
        # `effective_end`, not `m.end()` -- see this match's own
        # `effective_end` computation above: identical to `m.end()` for
        # every case except a genuine multi-line `$$` BLOCK math opener,
        # where it's the independently-verified REAL closer position
        # rather than `_MATH_RE`'s own (possibly fake-closer-stopping)
        # match end.
        cursor = effective_end
    if cursor < endpos:
        items.append(("text", cursor, endpos))
    return items


# Kept in sync with render.py's own identical `_STRIP_CHARS` -- can't just
# import it from there (render.py already imports FROM this module, so the
# reverse import would be circular). ASCII whitespace only, NOT Python's
# bare `str.strip()` -- found auditing this in round 24: `str.strip()`
# treats every Unicode category-Zs whitespace character (NBSP U+00A0,
# IDEOGRAPHIC SPACE U+3000, etc.) as blank too, not just ASCII whitespace,
# so a wikilink target/heading/display consisting of, or starting/ending
# in, one of those got it silently discarded -- the exact bug class round
# 12 already fixed for render.py's own wikilink-token parsing (see that
# module's `_STRIP_CHARS` docstring), but `resolve_target_path()` below
# (which every wikilink render AND get_backlinks()/get_link_graph()/the
# JSON API's `links` field funnel a target through to actually resolve it)
# and `extract_wikilinks()` (this module's own raw-text extractor, used by
# the same backlinks/graph/JSON-links call sites) both independently
# re-stripped with a bare `.strip()`, undoing that exact preservation right
# before the lookup that actually matters.
_STRIP_CHARS = " \t\n\r\f\v"


def link_parts(m: re.Match[str], prefix: str = "") -> tuple[str, str]:
    """The `(target, heading)` a wikilink match really addresses, with GFM's
    table-pipe escape removed.

    ONE function for both sides of this module's central invariant: render.py
    calls it from `_parse_wikilink`/`_parse_embed`/`_parse_embed_block` (with
    the `wl_`/`em_`/`eb_` group prefixes) and this module calls it from
    `extract_wikilinks()`/`extract_asset_embed_targets()`/
    `retarget_wikilinks()`. The extractor and the renderer have to produce the
    same target for every spelling, so the rule lives in one body rather than
    in six.

    **The rule.** When the `display` group is present -- i.e. the match really
    contains a `|` -- one trailing backslash is removed from the group that
    ABUTS that pipe: the heading when the link has one, the target otherwise.
    Exactly one, so `[[Page\\\\|shown]]` (an escaped backslash, then the
    display pipe) still addresses `Page\\`, and the group's raw text is
    tested BEFORE stripping whitespace, so `[[Page\\ |shown]]` -- where the
    backslash escapes nothing, a space is not CommonMark punctuation -- keeps
    its backslash.

    **Why the renderer had to change and not the author.** `\\|` is a
    backslash escape of ASCII punctuation, which CommonMark honours in every
    inline context and GFM additionally honours when it splits a table row
    into cells (mistune's `plugins.table._is_escaped_pipe`, an odd-backslash
    count, is that rule). Measured against `render_page_html()` as the oracle:
    `a \\| b` renders `<p>a | b</p>`, and `| x \\| y |` is ONE cell reading
    `x | y`. Every inline construct in this codebase honoured it except this
    one, because a wikilink match claims its whole span raw before mistune's
    own `escape` rule can act -- so the backslash the author wrote to keep the
    table alive landed inside the link instead, and all three spellings broke:
    `[[Page.md\\|shown]]` asked for the page `Page.md\\` (a red link beside
    an existing `Page.md`, a phantom node in `/graph` and `check_links`, no
    backlink on the real page), `![[logo.png\\|label]]` stopped ending in an
    embeddable extension and left the attachment world entirely, and
    `[[Page.md#^blk\\|shown]]` resolved blue with an anchor -- `#blk\\` --
    that nothing on the page answers to.

    **Scope.** The unescape is NOT conditioned on being inside a table cell,
    and deliberately so. Two reasons, one measured and one structural. The
    measured one: `\\|` is an escape outside a table too (`a \\| b` above),
    so a table-only rule would be narrower than CommonMark, not equal to it.
    The structural one: mistune's `InlineState` carries no table-cell flag and
    a table cell's text reaches the inline parser byte-identical to the same
    text in a paragraph (`_split_table_cells()` splits, it does not unescape),
    so a table-scoped rule could only be built by re-implementing GFM table
    block detection inside this module -- the hand-copied grammar this file's
    shared `WIKILINK_TEXT_*` classes exist to prevent. The residual is stated
    with its number in
    `tests/test_markup.py::test_the_table_pipe_escape_is_honoured_wherever_commonmark_honours_it`.
    """
    raw_target = m.group(prefix + "target") or ""
    raw_heading = m.group(prefix + "heading")
    if m.group(prefix + "display") is not None:
        if raw_heading is not None:
            raw_heading = _unescaped_pipe_tail(raw_heading)
        else:
            raw_target = _unescaped_pipe_tail(raw_target)
    return raw_target.strip(_STRIP_CHARS), (raw_heading or "").strip(_STRIP_CHARS)


def _unescaped_pipe_tail(group: str) -> str:
    """`group` with the single backslash that escaped the following `|`
    removed, if it is there.

    Tested on the RAW group, not the stripped one: the backslash has to
    literally abut the pipe to be escaping it. `\\ |` is a literal backslash
    followed by an unescaped pipe (CommonMark escapes punctuation, and a space
    is not punctuation) -- and mistune's table plugin agrees, since
    `_is_escaped_pipe()` counts the whole RUN of backslashes abutting the `|`
    and returns `count % 2 == 1`; a space ends that run at zero.

    This paragraph said for one round that the function "only inspects the
    character immediately before the `|`", which is not merely imprecise --
    it predicts the OPPOSITE verdict for the next spelling this module has to
    agree about. `[[Page.md\\\\|shown]]` has a backslash immediately before the
    pipe, so a character-only rule calls that pipe escaped and the table
    survives; parity calls it LIVE and the table dies, which is what
    `_PIPE_ESCAPE_SPELLINGS`' `keeps_table=False` row for that spelling
    asserts and what the renderer does (measured). Stripping exactly ONE
    backslash below is the same rule's other half: an even run stays even, so
    a pipe mistune left live is still live after the strip.
    """
    return group[:-1] if group.endswith("\\") else group


# Requires the '#' to not be preceded by a non-space character (so "C#" or a
# URL fragment doesn't count) and to be followed by at least one tag
# character. ATX headings ("# Heading") are stripped out at the markdown
# *block* level before inline text is ever scanned for tags, so they don't
# need special-casing here.
#
# First-char class is `[^\W\d_]` ("a word character that's neither a digit
# nor underscore"), not `[A-Za-z]` -- the latter silently dropped any tag
# starting with a non-ASCII letter (found auditing this: `#버그`/`#진행중`
# extracted as an empty set, no error, just missing from the tag index --
# a real gap for a wiki whose actual content is Korean). `\w` under Python's
# default Unicode matching already covers Hangul/etc. as word characters,
# so excluding just digits/underscore from it is the standard idiom for
# "starts with a letter, in any language" without a third-party regex
# engine. `#123` (a bare number) still correctly isn't a tag.
#
_COMBINING_MARK_CATEGORIES = frozenset({"Mn", "Mc", "Me"})


def extend_past_combining_marks(text: str, end: int) -> int:
    """Extends a match's end index past any Unicode combining marks
    (category Mn/Mc/Me) immediately following it in `text`.

    Every remaining call site is a defensive no-op, and that is the honest
    description -- found auditing this in round 47. Reason (1) here used to
    claim blockref.py's `_strip_block_id()` "still needs a post-match extend
    to decide which of several `\\^word` matches reaches the true end of the
    (rstripped) text", which is not so: `_BLOCK_ID_RE` bakes in the same
    `COMBINING_MARK_CHAR_CLASS_RANGES` this function's own predicate derives,
    its trailing `*` is greedy with nothing after it to backtrack for, so the
    character at `m.end()` is by construction never a mark and the extend can
    never advance (checked over all 2450 Mn/Mc/Me codepoints). The "which
    match wins" decision is settled by `m.end()` alone. The same is true of
    render.py's `_parse_tag()` and of `extract_tags()` below, for the same
    reason (round 26; see `_TAG_RE`'s own comment).

    Kept, rather than deleted, because a mark that somehow trails past a
    match end is exactly the failure these three sites were hardened against
    twice (rounds 20 and 26) and the check costs one comparison -- but it is
    belt-and-braces, not the reason any of them work.
    """
    while end < len(text) and unicodedata.category(text[end]) in _COMBINING_MARK_CATEGORIES:
        end += 1
    return end


def _build_combining_mark_char_class_ranges() -> str:
    """Computes a regex character-class fragment -- a string of
    `\\Uxxxxxxxx` / `\\Uxxxxxxxx-\\Uxxxxxxxx` escapes -- covering EVERY
    Unicode codepoint in category Mn/Mc/Me, for embedding directly inside
    ANOTHER character class.

    Originally added (round 25) only for callout.py's `CALLOUT_MARKER`/
    `_CALLOUT_HEAD_RE`, whose regex needs to reach a REQUIRED trailing
    literal character (`]`) inside the very same match, so any combining
    mark not already part of the character class broke the match entirely
    before a post-hoc `extend_past_combining_marks()` call could ever run.

    As of round 26, ALSO embedded directly into this module's own `_TAG_RE`
    (below), render.py's `_TAG_PATTERN`, and blockref.py's `_BLOCK_ID_RE` --
    round 25's own docstring here assumed those three could keep using the
    simpler "match with a plain `\\w`-based class first, extend past
    combining marks afterward" approach, on the (false) assumption that
    combining marks only ever appear in ONE trailing run right after the
    matched text. True for a single trailing Latin accent (`#café` in NFD:
    base letters, then one combining mark, then the match ends) -- false
    for scripts where marks are interspersed mid-word (Hebrew nikud, Arabic
    tashkeel, Thai vowel/tone marks, Devanagari matras: base letter, mark,
    base letter, mark, ...). For those, the old `\\w`-based class stopped
    at the FIRST mid-word mark it couldn't recognize, the one-shot
    `extend_past_combining_marks()` call advanced past just that one run
    and stopped, and nothing resumed matching the remaining word characters
    after it -- silently truncating a `#tag` (with the remainder leaking as
    unlinked plain text right after the rendered `<a>`) and rejecting a
    `^block-id` marker outright (found auditing this in round 26; see
    those two files' own comments for the concrete Hebrew example).

    Round 21's original fix for callout.py only covered `\\u0300-\\u036f`
    (the Combining Diacritical Marks block -- combining marks used with
    Latin/Greek/Cyrillic base letters). Real, but incomplete: it silently
    missed Devanagari matras, Thai vowel/tone marks, Arabic Tashkeel,
    Hebrew nikud, and every other script's own combining marks (found
    auditing this in round 25).

    Computed ONCE, at import time (a real but one-time ~150-200ms cost,
    not a per-request one) by asking `unicodedata` directly, rather than
    hand-transcribing a fixed list of 300+ discontiguous ranges: deriving
    the full, correct set programmatically is far less error-prone than
    hand-curating (and needing to keep in sync across Python/Unicode
    version upgrades) that many ranges by hand.
    """
    ranges: list[tuple[int, int]] = []
    range_start: int | None = None
    for codepoint in range(sys.maxunicode + 1):
        is_mark = unicodedata.category(chr(codepoint)) in _COMBINING_MARK_CATEGORIES
        if is_mark and range_start is None:
            range_start = codepoint
        elif not is_mark and range_start is not None:
            ranges.append((range_start, codepoint - 1))
            range_start = None
    if range_start is not None:
        ranges.append((range_start, sys.maxunicode))
    return "".join(f"\\U{lo:08x}" if lo == hi else f"\\U{lo:08x}-\\U{hi:08x}" for lo, hi in ranges)


#: Public (no leading underscore) because callout.py/render.py/blockref.py
#: all import it -- see `_build_combining_mark_char_class_ranges()`'s own
#: docstring for why.
COMBINING_MARK_CHAR_CLASS_RANGES = _build_combining_mark_char_class_ranges()

# `\w` does NOT, however, match a combining mark (Unicode category Mn/Mc/
# Me, e.g. U+0301 COMBINING ACUTE ACCENT) -- only the base letter it
# attaches to. An NFD-decomposed accented character (a legitimate, common
# alternate encoding of the exact same visible text -- routinely produced
# by different editors/IMEs/OS text layers, the identical class of
# variance `LocalFileStorage._lock_for()`'s own docstring already treats
# as real for this wiki's actual content, not contrived) makes a plain
# `\w`-based regex stop matching right after the base letter, silently
# dropping the diacritic from the captured tag text (found auditing this
# in round 20: `#café` written in NFD extracted as `cafe`, not `café`) --
# or, for scripts whose marks appear mid-word rather than only trailing
# (Hebrew nikud, Arabic tashkeel, Thai vowel/tone marks, Devanagari
# matras), silently TRUNCATE the tag at the first mid-word mark instead of
# just losing the last character (found auditing this in round 26 --
# round 20's original fix here only handled the trailing-accent case via a
# post-hoc `extend_past_combining_marks()` call, which can't recover a
# mid-word gap since nothing resumes `\w`-matching after it runs once).
# `COMBINING_MARK_CHAR_CLASS_RANGES` (every Unicode Mn/Mc/Me codepoint,
# built once at import time just above) is baked directly into this
# character class instead, matching the approach callout.py's
# `CALLOUT_MARKER`/`_CALLOUT_HEAD_RE` already used starting round 25 -- so
# marks anywhere in the word, not just a single trailing run, are matched
# in the same pass as the base letters around them.
_TAG_RE = re.compile(r"(?<!\S)#(?P<tag>[^\W\d_][\w/" + COMBINING_MARK_CHAR_CLASS_RANGES + r"-]*)")

# Mirrors `callout.py`'s own `CALLOUT_MARKER` exactly -- kept in sync
# manually, not shared via import: `callout.py` itself imports FROM this
# module (`from moziwiki import markup`), so the reverse import would be
# circular, the identical constraint `_COMMENT_RE`'s own comment above
# already documents for a different pair of modules (`markup.py`/
# `render.py`). Used only to detect "is this the FIRST line of a fresh
# blockquote ALSO shaped like a callout marker" for
# `_split_into_scan_chunks()` below -- see that use site's own comment
# (round 37) for why this line's content needs to be treated as inert.
_CALLOUT_MARKER_LINE_RE = re.compile(
    r"^ {0,3}>[ \t]?\[!(?P<callout_type>[^\W\d_][\w" + COMBINING_MARK_CHAR_CLASS_RANGES + r"-]*)\]"
    r"(?P<callout_fold>[+-]?)(?P<callout_title>[^\n]*)$",
)


def split_frontmatter(content: str) -> tuple[dict, str]:
    """Splits a leading YAML frontmatter block (`---\\n...\\n---\\n`) off `content`.

    Returns `({}, content)` unchanged if there's no frontmatter block, or if
    the block doesn't parse as a YAML mapping — a bare leading `---` is also
    valid CommonMark (a thematic break / setext heading underline), so we
    only treat it as frontmatter if it both closes with a second `---`/`...`
    marker *and* parses as a dict.

    A leading BOM (U+FEFF -- common from Windows editors like Notepad,
    PowerShell's default `Out-File`/`Set-Content` encoding, or Excel/
    Office "Save As UTF-8") is stripped first, if present: it defeats
    `_FRONTMATTER_RE`'s `\\A---` anchor outright, since `'\\ufeff---'`
    doesn't start with `'---'`. `LocalFileStorage` reads every page with
    `read_text(encoding="utf-8")` (not `"utf-8-sig"`), so a BOM survives
    verbatim into `content` rather than being stripped on load, and
    nothing else in the read/write path strips it either. Silently
    discarding a real page's entire frontmatter block this way is bad
    enough on its own (title/tags/etc. all vanish with no error), but it
    gets actively worse: a two-line `key: value\\n---` frontmatter block is
    exactly CommonMark's setext-H2 syntax (a paragraph immediately
    followed by a line of `-`), so the un-stripped block then gets picked
    up by mistune's own setext_heading rule and rendered as one giant,
    garbled `<h2>` containing the raw YAML text -- visible content
    corruption, not just missing metadata (found auditing this in
    round 12). A BOM is only ever meaningful as the very first character
    of a text stream, so stripping at most one from position 0 -- not
    scanning for it anywhere else in `content` -- is the correct fix, not
    a broad/lossy one.
    """
    content = content.removeprefix("\ufeff")
    m = _FRONTMATTER_RE.match(content)
    if not m:
        return {}, content
    try:
        meta = yaml.safe_load(m.group("yaml"))
    except (yaml.YAMLError, RecursionError):
        # `RecursionError` alongside `yaml.YAMLError` -- found auditing
        # this in round 47. PyYAML's composer is recursive descent, so a
        # block of deeply nested flow collections (`a: [[[[...`, ~600
        # brackets, under 700 bytes) exhausts CPython's frame limit and
        # raises the BUILTIN `RecursionError`, which is not a
        # `YAMLError` subclass and so escaped this handler entirely --
        # against this docstring's own promise to return `({}, content)`
        # for a block that "doesn't parse as a YAML mapping", which such
        # a block manifestly does not. The blast radius is the whole
        # wiki, not the one page: `extract_tags()`/`extract_aliases()`
        # run this over EVERY page's content on every backlinks, graph
        # and tag request (the deliberate no-persisted-index design), so
        # a single such file -- and a vault is a real directory, so it
        # can arrive by git pull or Obsidian without ever passing
        # through this app -- turned `GET /graph` and every `/wiki/*`
        # view into a 500 until someone found and deleted it. A frame
        # limit is not a parse error in Python's type hierarchy, but it
        # is one here: the input is malformed, and the documented
        # answer to malformed is "not frontmatter".
        return {}, content
    if not isinstance(meta, dict):
        return {}, content
    return meta, content[m.end() :]


#: What an `![[...]]` embed can be, by kind. Defined here, in the lowest
#: layer, because three modules have to agree and previously only one of them
#: knew: `render.py` picks the element, `routers/assets.py` uses the same set
#: as its serving allowlist -- and the extractors below did not, so they
#: normalized the target to `diagram.png.md` and reported a perfectly good
#: attachment embed as a link to a missing page.
#:
#: Split by kind rather than kept as one list because each kind needs a
#: different HTML element, but kept in ONE module so the three consumers
#: cannot drift -- the same reasoning that moved the original single tuple
#: here (docs/SPEC.md section 4.8).
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif")
PDF_EXTENSIONS = (".pdf",)
VIDEO_EXTENSIONS = (".mp4", ".webm", ".ogv")
AUDIO_EXTENSIONS = (".mp3", ".wav", ".m4a", ".ogg", ".flac")
#: The fifth kind, added 2026-08-26 (docs/SPEC.md section 4.10 D5's
#: amendment). Unlike the other four this kind has no browser element that
#: displays it: `moziwiki/office.py` reads the file into data and a template
#: renders it into the preview dialog, so the file IS shown -- by this app
#: rather than by the browser. `.xls`/`.doc` are deliberately NOT here: they
#: are a different, pre-OOXML container that nothing in this app can read, so
#: they stay a 404 rather than becoming a download that pretends otherwise.
OFFICE_EXTENSIONS = (".xlsx", ".docx")

#: Everything `![[...]]` renders as an attachment, and -- deliberately the
#: same set -- everything `/assets/*` will serve. Not two constants with
#: identical contents: a file this app has no way to SHOW has no reason to be
#: downloadable from an embed-serving route either, and the moment the two
#: lists exist separately they start disagreeing about `.pdf` (docs/SPEC.md
#: section 4.10 D5).
#:
#: `.xlsx`/`.docx` joined the set on 2026-08-26 and the invariant survived
#: rather than being weakened, which is why this is still one constant and not
#: the `SERVABLE_EXTENSIONS` split D5 anticipated: the test for membership was
#: never "does a browser render it inline", it was "can this app show it", and
#: the answer for the two Office formats became yes when `office.py` learned
#: to read them. Formats outside this set (`.zip`, `.csv`, `.xls`, `.doc`)
#: stay a 404, which is the same answer they gave before.
EMBEDDABLE_EXTENSIONS = IMAGE_EXTENSIONS + PDF_EXTENSIONS + VIDEO_EXTENSIONS + AUDIO_EXTENSIONS + OFFICE_EXTENSIONS


@dataclass(frozen=True)
class WikiLink:
    target: str
    heading: str | None
    display: str | None
    is_embed: bool


def is_asset_embed(link: WikiLink) -> bool:
    """True if `link` is an attachment embed -- `![[diagram.png]]` -- and
    therefore not a reference to a page at all.

    Scoped to EMBEDS on purpose, mirroring `render.py` exactly: only
    `![[...]]` checks the extension there, so a plain `[[diagram.png]]`
    (no `!`) really is a link to a page named `diagram.png.md`, and
    treating it as an asset here would disagree with what the reader sees.

    Attachments are a core part of what makes a directory an Obsidian
    vault, so without this every image in the wiki showed up as a broken
    link in `check-links` and as a ghost node in the graph -- training
    authors and agents to "fix" links that were already correct, which is
    the same failure mode frontmatter aliases had (docs/SPEC.md §8).

    Tracks `EMBEDDABLE_EXTENSIONS`, not just images, and that coupling is
    the whole point: section 4.8 noted that `![[report.pdf]]` being reported
    as a missing `report.pdf.md` was CORRECT while the renderer showed it as
    a missing note, and that the two had to change together the day the
    renderer learned PDFs. This is that day. Widening one without the other
    is how the wiki starts either lying about broken PDFs or demanding pages
    named after them.
    """
    return link.is_embed and link.target.lower().endswith(EMBEDDABLE_EXTENSIONS)


def _embed_marker_is_live(body: str, m: re.Match[str]) -> bool:
    """True if the `!` in front of this `_WIKILINK_RE` match is a real
    embed marker rather than an escaped literal.

    Factored out of `extract_wikilinks()` in round 48 so that
    `retarget_wikilinks()` can ask the same question of the same scan --
    it is the `is_embed` half of `is_asset_embed()`, and a second copy of
    the parity rule below is exactly how the two would drift apart.
    """
    embed_start = m.start("embed")
    # A `!` preceded by an ODD number of backslashes (`\![[Target]]`,
    # `\\\![[Target]]`, ...) is an escaped literal, not a live embed
    # marker -- mistune's own built-in `escape` inline rule consumes
    # backslash-escape pairs two characters at a time, left to right,
    # BEFORE render.py's wikilink/wikiembed rules ever see any of it
    # (see render.py's `_WIKILINK_PATTERN` comment for the full
    # mechanism): each `\\` pair collapses to one literal rendered
    # backslash, and only a single, UNPAIRED trailing backslash
    # actually escapes the `!` that follows it -- so backslash COUNT
    # PARITY is what determines whether the eventual `!` is escaped,
    # not merely whether the one character immediately before it
    # happens to be a backslash. An EVEN number of backslashes (found
    # auditing this in round 23, after round 20 only handled the
    # single-backslash case and its own docstring explicitly scoped
    # down to "this one, single-character case rather than fully
    # solving" it) pairs up completely, leaving `!` fully unescaped --
    # a REAL, rendered embed -- but the round-20 version of this check
    # only ever looked at the ONE character directly before `!`, saw
    # a backslash, and wrongly concluded `is_embed=False` regardless
    # of how many backslashes actually preceded it. This raw-text
    # regex has no actual awareness of mistune's escape processing
    # (it's a "best-effort" extractor over raw text, per
    # `extract_wikilinks()`'s own docstring) -- counting consecutive backslashes
    # here is enough to correctly mirror mistune's own pairing
    # behavior without reimplementing its inline parser. Counted
    # against `body` (the ORIGINAL, un-mutated text `_scan_real_content()`
    # itself scans, per its own docstring), not a comment-stripped
    # copy -- found auditing this in round 28: stripping first could
    # bring a backslash and `!` artificially "adjacent" that were
    # never adjacent in the real source (e.g. `\%%c%%![[Target]]`),
    # flipping this parity check's result versus what mistune's own
    # escape rule -- which only ever looks at the RAW source, not a
    # post-hoc-edited copy of it -- actually produces.
    preceding_backslashes = 0
    while embed_start - preceding_backslashes - 1 >= 0 and body[embed_start - preceding_backslashes - 1] == "\\":
        preceding_backslashes += 1
    return embed_start != -1 and preceding_backslashes % 2 == 0


#: `scheme:`, a site-absolute path, a same-page fragment, a query, or a climb
#: out of the wiki (`../issues`): never a page name.
_NOT_A_PAGE_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:|[/#?]|\.\./")
#: A trailing `.py`/`.png`-like extension. It must start with a letter so that
#: `Meeting-2026.11.24` stays a page name.
_FILE_EXTENSION_RE = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,7}$")


def markdown_link_target(dest: str) -> tuple[str, str] | None:
    """The `(page, heading)` a markdown link destination names, GitHub Wiki
    style (`[text](Page-Name#heading)`), or None if it is not a page link.

    Shared by the renderer and `extract_wikilinks()` so that what is clickable
    and what is in the graph stay the same set.
    """
    if _NOT_A_PAGE_RE.match(dest):
        return None
    path, _, heading = dest.partition("#")
    path = unquote(path).removeprefix("./").strip(_STRIP_CHARS)
    if not path or path.endswith("/") or "?" in path:
        return None
    if _FILE_EXTENSION_RE.search(path) and not path.lower().endswith(".md"):
        return None
    return path, unquote(heading)


def markdown_link_stays_relative(target: str, path_index: dict[str, list[str]]) -> bool:
    """Whether `[x](Page.md)` must be left for the browser to resolve.

    With the extension spelled out, the link already works relative to the
    current folder. When several pages share the name, picking one here could
    send it to a different page than the one it opens today.
    """
    key = unicodedata.normalize("NFC", target)
    return target.lower().endswith(".md") and len(path_index.get(key, ())) > 1


def extract_wikilinks(content: str) -> list[WikiLink]:
    """Best-effort `[[...]]` / `![[...]]` / `[text](Page)` extraction from raw
    markdown text.

    Frontmatter is split off and NOT scanned -- found auditing this in
    round 26: unlike this module's own sibling `extract_tags()` (which
    explicitly calls `split_frontmatter()` first and merges the
    frontmatter's own `tags:` property back in separately, by deliberate
    design), this function used to run its `[[...]]` regex over the FULL
    raw content, frontmatter included. Every call site that actually
    RENDERS a page's HTML (routers/views.py's `view_page()`) already splits
    frontmatter off first and only feeds the body to `render.render_page_html()`
    -- so a wikilink-shaped string sitting inside a frontmatter property
    value (e.g. a `related:`/`source:` property referencing another page by
    `[[wikilink]]` syntax -- a real, common Obsidian-vault authoring
    pattern, notably used by plugins like Dataview/Breadcrumbs) was NEVER
    rendered as a clickable link anywhere on the actual page, while every
    call site that computes link *data* from raw content (this function,
    via `_page_read()`'s `PageRead.links`, `get_backlinks()`, and
    `get_link_graph()`) counted it as a genuine link anyway -- producing a
    phantom backlink/graph edge/`links` entry with no corresponding visible
    link anywhere on the rendered page. Unlike `extract_tags()`, there's no
    frontmatter-side equivalent to merge back in here: Obsidian has no
    frontmatter property that means "this page links to that page" the way
    `tags:` means "this page has that tag", so simply not scanning
    frontmatter (rather than scanning-and-merging) is the complete fix.

    `%%comment%%` spans are ALSO resolved against wikilink boundaries
    before scanning (round 27 introduced this fix as a blind global strip,
    replaced in round 28 by `_scan_real_content()`'s boundary-aware
    combined scan -- see that function's own docstring for the full
    mechanism/reasoning) -- content inside a REAL Obsidian comment is just
    as invisible on the rendered page as frontmatter is (render.py's
    `wikicomment` inline plugin renders it as nothing at all, per
    docs/SPEC.md §5.3.2), so a `[[Target]]` an author deliberately hid
    inside `%%...%%` (an ordinary way to leave a draft/internal cross-
    reference in the source without it appearing on the page) must not be
    counted as a real link here. But a blind, order-blind strip (round 27)
    over-corrected: it could also merge text that was never actually
    contiguous in the real render (a comment landing INSIDE what would
    otherwise be a wikilink target -- e.g. `[[Ta%%c%%rget]]` -- is real,
    literal target text in mistune's actual greedy match, per its target
    character class already tolerating `%`, never a nested comment at
    all) -- `_scan_real_content()` resolves this the same way mistune's
    own left-to-right, leftmost-trigger-wins inline scanner does.
    """
    _frontmatter, body = split_frontmatter(content)
    links = []
    for item in _scan_real_content(body):
        if item[0] == "mdlink":
            page = markdown_link_target(item[1].group("angle") or item[1].group("bare") or "")
            if page is not None:
                links.append(WikiLink(target=page[0], heading=page[1] or None, display=None, is_embed=False))
            continue
        if item[0] != "link":
            continue
        m = item[1]
        is_embed = _embed_marker_is_live(body, m)
        target, heading = link_parts(m)
        if not target:
            # A whitespace-only target (e.g. `[[   ]]`) -- found auditing
            # this in round 30, the identical bug render.py's
            # `_parse_wikilink()`/`_parse_embed()` were hardened against
            # in the same round (see their own comments for the full
            # mechanism): `_WIKILINK_RE`'s `target` group uses `+` (one-
            # or-more), not `*`, specifically so a genuinely empty
            # `[[]]` never matches at all -- but that alone doesn't rule
            # out a match consisting of nothing but spaces, which still
            # strips down to an empty string here. The real renderer no
            # longer treats this as a live link at all (falls back to
            # literal text instead) -- this extractor must agree, or it
            # produces a phantom `WikiLink(target='', ...)` with no
            # corresponding visible link anywhere on the rendered page,
            # propagating into `PageRead.links`/`get_backlinks()`/
            # `get_link_graph()` as a nonsensical empty-string-named
            # link/graph node.
            continue
        links.append(
            WikiLink(
                target=target,
                heading=heading or None,
                display=(m.group("display") or "").strip(_STRIP_CHARS) or None,
                is_embed=is_embed,
            ),
        )
    return links


def extract_tags(content: str) -> set[str]:
    """Best-effort `#tag` extraction, merged with any frontmatter `tags:`
    property. Obsidian treats both as first-class, equally-weighted tags
    (a page's tag pane doesn't distinguish where a tag came from), so the
    tag index built on top of this (routers/views.py's `tag_view`) needs
    both merged into one set rather than just the inline `#tag` occurrences.

    Every returned tag is NFC-normalized (found auditing this in round
    20, the same fix `resolve_target_path()` already got for wikilink
    targets in an earlier round -- see that function's docstring on why
    comparing differently-composed-but-visually-identical strings as
    unequal is just a bug): without it, two pages using the same tag
    typed in different Unicode compositions (e.g. NFC-precomposed vs.
    NFD-decomposed Hangul -- both display identically, a real scenario
    for this wiki's own Korean content depending on which IME/editor
    produced them) would silently become two distinct tags to every
    caller (`tag_view()`'s `in` check, `LocalFileStorage.get_link_graph()`'s
    `page_tags`), instead of the one tag a user actually sees.

    `%%comment%%` spans are excluded from the text scanned for inline
    `#tag`s via `_scan_real_content()` (round 27 introduced this as a
    blind global strip, replaced in round 28 by that boundary-aware
    combined scan -- see its own and `extract_wikilinks()`'s docstrings
    for the full reasoning/mechanism). Only applies to the INLINE half of
    this function: a `tags:` frontmatter property has no `%%...%%` comment
    syntax of its own (YAML, not markdown), so `_frontmatter_tags(frontmatter)`
    below is unaffected.

    Each real-content text run is scanned for `#tag`s via
    `_TAG_RE.finditer(body_scanned, start, end)` -- `pos`/`endpos` bounds
    on the whole masked copy of `body`, not `_TAG_RE.finditer()` over an
    isolated substring copy (this used to say "the ORIGINAL `body`
    string", which stopped being true when the code mask landed and was
    corrected in round 47) -- found auditing this in round 28:
    `_TAG_RE`'s own
    `(?<!\\S)` lookbehind (a tag must not be glued directly onto other
    content) needs to see the REAL character actually preceding a run's
    start in `body` (e.g. a `]` immediately before, from an adjacent
    wikilink match with no separating whitespace) to correctly agree with
    what mistune's own identical lookbehind would decide there -- an
    isolated substring's own position 0 would incorrectly look like
    "start of string" (always satisfying the lookbehind) regardless of
    what real character came before it.

    That argument is right about an INLINE neighbour and was measurably
    backwards about a character the BLOCK parser consumed -- a table
    cell's `|`, a quote line's `>` -- which the scanned copy never
    reaches `_TAG_RE` with any more: see
    `_mask_block_structure_markers()` for the round-50 finding.
    """
    frontmatter, body = split_frontmatter(content)
    # Scanned against the CODE-MASKED copy, not `body` itself. Everything
    # `_scan_real_content()` resolves is already computed against that view
    # (see `_mask_code`), but what it hands back for a fenced block is an
    # ordinary "text" span -- a code fence is not a comment or a wikilink --
    # so a `#tag` inside one still matched here while the renderer showed it
    # as literal code. Wikilinks never had this gap because they come
    # straight out of that scan; tags re-scan, so they have to re-scan the
    # same view of the document.
    #
    # The two views differ by exactly one thing, and the comment here used
    # to claim they did not: `_scan_real_content()` resolves comments and
    # math against a FOOTNOTE-masked copy as well, so it recognizes neither
    # inside a footnote definition. `_mask_hidden_content_in_footnote_
    # definitions()` scans each definition on its own and blanks what it
    # hides, which is what closes that gap -- see there for the round-47
    # finding.
    #
    # `_blank_span` is length-preserving, so every offset below stays valid,
    # and this function's own lookbehind reasoning is untouched for an
    # INLINE neighbour: only code CONTENT becomes spaces, so a tag sitting
    # right after a wikilink's `]` still sees that real character.
    #
    # `_mask_block_structure_markers()` is the outermost pass and the one
    # exception to that sentence -- round 50. It blanks precisely the
    # characters mistune's BLOCK parser ate before its own inline scan ever
    # ran, which is the only way this lookbehind can agree with the
    # renderer's identical one at the head of a table cell or a quote line.
    canonical_body = _crlf_canonical(body)
    body_scanned = _mask_block_structure_markers(
        _mask_hidden_content_in_footnote_definitions(
            _mask_code(_mask_link_reference_definitions(canonical_body), source=canonical_body),
            canonical_body,
        ),
        canonical_body,
    )
    inline_tags = set()
    for item in _scan_real_content(body):
        if item[0] != "text":
            continue
        _kind, start, end = item
        for m in _TAG_RE.finditer(body_scanned, start, end):
            # Clamped to `end` -- a comment's own opening `%%` delimiter
            # can never itself be mistaken for a combining mark (category
            # Mn/Mc/Me), so this never actually fires in practice, but the
            # clamp keeps this provably safe against ever pulling
            # characters from INSIDE a real comment span into a tag,
            # rather than relying on that being true today.
            tag_end = min(extend_past_combining_marks(body_scanned, m.end("tag")), end)
            inline_tags.add(unicodedata.normalize("NFC", body_scanned[m.start("tag") : tag_end]))
    return inline_tags | _frontmatter_tags(frontmatter)


def _frontmatter_tags(frontmatter: dict) -> set[str]:
    """Normalizes the `tags` frontmatter property into a flat set of tags.

    Obsidian accepts either a YAML list (`tags: [a, b]`) or a single scalar,
    and the scalar (or a list item) may itself be a comma-separated string
    (`tags: a, b`) -- both forms show up in real vaults, so both are
    handled. A leading `#` (some people write `tags: [#a]`) is stripped to
    match the bare form `#a` would extract as; blank entries are dropped.
    """
    raw = frontmatter.get("tags")
    if raw is None:
        return set()
    values = raw if isinstance(raw, list) else [raw]
    tags: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            # `not isinstance(value, str)` as of round 47, generalizing the
            # `None`/list/dict guard this used to be -- the two cases below
            # are still the reasons it exists, and a THIRD one joined them:
            # PyYAML resolves YAML 1.1 scalars, so `tags: [research, no]`
            # arrives as `[..., False]` and `tags: [0755]` as `[493]`, and
            # `str()` then produced `"False"`/`"493"` -- the same phantom
            # the `None` case describes, with the same "no relationship to
            # anything the author wrote" problem, and no way to recover the
            # text that was typed from a value PyYAML has already resolved.
            # Emitting nothing is never worse than emitting a fabricated
            # name: a frontmatter tag is not rendered anywhere on the page
            # either way, and for `extract_aliases()` below it is strictly
            # better, since `aliases: [no, Off]` used to COLLAPSE two
            # declared names into the single wrong alias `False` -- so
            # neither real name resolved, and one bogus one did. A purely
            # numeric tag has no inline counterpart to lose, either:
            # `_TAG_RE`'s own comment records that `#123` is deliberately
            # not a tag.
            #
            # `None`: a blank list item (`tags:\n  - a\n  -\n  - c`, valid
            # YAML that parses to `['a', None, 'c']` -- a plausible typo,
            # not a contrived input) used to sail through this guard
            # (it only checked list/dict) and get handed to `str(value)`
            # below, which turns it into the four-character literal string
            # "None" -- a phantom tag with no relationship to anything the
            # author wrote, silently added to the page's real tag set
            # (found auditing this in round 11).
            #
            # list/dict: a `tags:` entry that's itself a list/dict (rather
            # than a scalar) isn't a shape Obsidian's frontmatter tags
            # actually use, and blindly str()'ing it is dangerous, not just
            # pointless: YAML's anchor/alias syntax (`&name`/`*name`) lets
            # a small (~500-byte) document describe an exponentially large
            # *shared-reference* structure -- each nesting level doubles by
            # referencing the previous level's alias twice -- that
            # yaml.safe_load() itself builds cheaply as a DAG (no blowup
            # there), but str() on a Python list/dict recursively
            # re-stringifies every element with no dedup, fully
            # materializing that exponential structure into one giant
            # string. Found auditing this: verified directly, a ~500-byte
            # frontmatter block took over a second at just 24 alias-nesting
            # levels with roughly 4x growth per +2 levels -- tens of
            # seconds to OOM well within a payload size PageWriteRequest's
            # own 20MB content cap wouldn't even notice. Since this
            # function runs once per page on every GET /tags/{tag} and
            # GET /graph(-page) request (routers/views.py's tag_view,
            # storage/local.py's get_link_graph), a single such page would
            # poison every subsequent visit to either view. Skipping a
            # list/dict-shaped entry here, before any str() call ever
            # touches it, closes this off at zero cost for the legitimate
            # case (real tag values are always scalars).
            continue
        for part in value.split(","):
            tag = part.strip().lstrip("#")
            if tag:
                # NFC-normalized for the same reason extract_tags()'s own
                # inline-#tag branch is -- see that function's docstring.
                tags.add(unicodedata.normalize("NFC", tag))
    return tags


def extract_aliases(content: str) -> list[str]:
    """The page's frontmatter `aliases:` — extra names it answers to.

    NOT the same feature as `[[target|display text]]` (docs/SPEC.md §8 is
    explicit about this confusion, so it's worth repeating here): that one
    changes what a SINGLE link shows, and is a property of the link.
    `aliases:` is a property of the TARGET page — it declares another name
    under which every link in the wiki can reach it. Obsidian opens
    `[[System Overview]]` on a page whose file is `System-Overview.md` when
    that page declares `aliases: ["System Overview"]`.

    Shape handling is deliberately identical to `_frontmatter_tags()`
    above -- YAML list, bare scalar, or comma-separated string -- and so
    are its two guards, for the same reasons documented there at length:
    `None` entries (a blank list item) would otherwise become the literal
    four-character alias "None", and a list/dict-shaped entry would be
    handed to `str()`, which is the YAML anchor/alias exponential-blowup
    vector that docstring describes. Do not simplify either away.

    Returned in declaration order with duplicates dropped, rather than as
    a set: `build_alias_index()` below resolves ties by `min()` on the
    PATH, so the alias order never decides anything -- but a stable order
    keeps this function's own output reproducible for tests and for any
    future "what does this page answer to" display.
    """
    frontmatter, _body = split_frontmatter(content)
    raw = frontmatter.get("aliases")
    if raw is None:
        return []
    values = raw if isinstance(raw, list) else [raw]
    aliases: list[str] = []
    seen: set[str] = set()
    for value in values:
        # See `_frontmatter_tags`'s own extensive comment on this exact
        # guard -- all three failure modes (phantom "None" entries, the
        # YAML-anchor str() blowup, and a YAML-typed scalar stringified as
        # a Python repr) apply here unchanged, the last one worst of all.
        if not isinstance(value, str):
            continue
        for part in value.split(","):
            alias = part.strip()
            if not alias:
                continue
            # NFC-normalized for the same reason `resolve_target_path()`
            # normalizes wikilink targets and `extract_tags()` normalizes
            # tags: an alias typed in one Unicode composition must match a
            # link typed in another. This matters more here than almost
            # anywhere else in this file -- the aliases in this wiki are
            # predominantly Korean (see the linkBrain import), which is
            # exactly where NFC/NFD divergence between editors is real.
            normalized = unicodedata.normalize("NFC", alias)
            if normalized not in seen:
                seen.add(normalized)
                aliases.append(normalized)
    return aliases


AliasIndex = Callable[[], dict[str, list[str]]] | None
"""A deferred `build_alias_index()` result, or `None` for "don't resolve aliases".

A thunk rather than the dict itself, everywhere it's threaded (see
`resolve_target_path`, and `render.render_page_html`'s own parameter of
this type): building the index requires reading every page's frontmatter,
so passing it eagerly would put a wiki-wide scan on the page-render path
for a fallback that, in practice, almost never fires. `None` is the
zero-cost default that reproduces the pre-alias behaviour exactly.
"""


def build_alias_index(pages: Iterable[tuple[str, str]]) -> dict[str, list[str]]:
    """Builds the `alias -> paths` lookup `resolve_target_path()` falls back to.

    `pages` is `(path, content)` pairs. Unlike `build_target_index()`,
    which needs only a path LIST, this needs every page's text -- aliases
    live in frontmatter, which is why this gap outlived every other
    Obsidian-syntax feature (docs/SPEC.md §8: the rest were solvable
    inside `render.py`, this one is not).

    Keys are NFC-normalized alias strings exactly as declared -- no `.md`
    is appended, because an alias is a NAME, not a filename. `[[System
    Overview]]` matches `aliases: ["System Overview"]`; `[[System
    Overview.md]]` does not, and shouldn't -- that spelling is a claim
    about a file, and it's `build_target_index()`'s job to answer it.

    Values are lists for the same reason `build_target_index()`'s are:
    two pages can legitimately declare the same alias (nothing prevents
    it, and nothing should -- it's a typo an author fixes, not a
    corruption to reject at read time), and `resolve_target_path()` breaks
    the tie the same deterministic `min()` way it already does for
    same-basename pages.
    """
    index: dict[str, list[str]] = {}
    for path, content in pages:
        for alias in extract_aliases(content):
            index.setdefault(alias, []).append(path)
    return index


def normalize_wikilink_target(target: str) -> str:
    """Normalizes a wikilink target's trailing `.md`: appended only if it
    isn't already there, checked case-insensitively.

    Case-insensitively, not `target.endswith(".md")`, because a target the
    author already typed *with* the extension but in different case (e.g.
    `[[Page.MD]]`) still "already has the extension" even though a real
    page path can only ever end in lowercase `.md` (see
    `LocalFileStorage._normalize_rel_path`) -- appending a second `.md`
    onto it would be wrong, not just redundant, producing a filename
    (`Page.MD.md`) that could never match a real page (found auditing
    this). This does NOT attempt to *resolve* `Page.MD` against a real
    `Page.md` case-insensitively -- that's the separate, already-deferred
    case-insensitive-filesystem-aliasing question (see
    `storage/local.py`'s module docstring, GPC-191); this only fixes what
    filename an unresolved target's own href/node-id normalizes to.

    Shared by `resolve_target_path` (below), `render.py`'s
    `unresolved_page_href`, and `storage/local.py`'s `get_link_graph` --
    three call sites that each used to carry a slightly different (or, in
    `get_link_graph`'s case, entirely missing) copy of this exact check.
    Missing it in `get_link_graph` specifically meant two differently-
    spelled-but-identical unresolved targets, e.g. `[[Missing]]` and
    `[[Missing.md]]`, showed up as two separate "not created yet" graph
    nodes instead of collapsing into the one they actually are.
    """
    return target if target.lower().endswith(".md") else f"{target}.md"


def _github_key(name: str) -> str:
    """GitHub Wiki opens `System-Overview` for `System Overview` and vice versa."""
    return name.replace("-", " ")


class TargetIndex(dict[str, list[str]]):
    """`build_target_index()`'s result. `github` is the same index under
    `_github_key()`, kept apart so that code iterating the real names
    (`ambiguous_targets()`) does not see these spellings, and built only when a
    link fails every exact lookup.
    """

    @cached_property
    def github(self) -> dict[str, list[str]]:
        index: dict[str, list[str]] = {}
        for name, paths in self.items():
            index.setdefault(_github_key(name), []).extend(paths)
        return index


#: Names that keep `.md` in their URL: without it, page `a/edit.md` would be the
#: edit screen of `a`. Also handed to the page scripts, so JavaScript syntax too.
PAGE_URL_KEEPS_MD = r"(\.md|/edit|/history|/versions/(\d+\.\d+|[0-9a-f]{7,40}))$"
_PAGE_URL_KEEPS_MD_RE = re.compile(PAGE_URL_KEEPS_MD)


def page_name(path: str) -> str:
    """A page path as people read it: `Decision-Log`, not `Decision-Log.md`."""
    return path.removesuffix(".md")


def page_url(path: str) -> str:
    """The screen that shows a page, `/wiki/Decision-Log`, like GitHub Wiki's."""
    name = page_name(path)
    return f"/wiki/{quote(path if _PAGE_URL_KEEPS_MD_RE.search(name) else name)}"


def front_pages(known_paths: Iterable[str]) -> list[str]:
    """The pages a wiki opens with, best first: GitHub's name for it, then MoniWiki's. Only at the top."""
    names = ("home.md", "frontpage.md")
    return sorted((path for path in known_paths if path.lower() in names), key=lambda path: names.index(path.lower()))


def page_path_from_url(name: str) -> str:
    """The page path a `/wiki/{name}` URL means, with or without `.md`."""
    return name if not name or name.endswith("/") else normalize_wikilink_target(name)


def build_target_index(known_paths: list[str]) -> TargetIndex:
    """Precomputes the NFC-normalized lookup structure `resolve_target_path()`
    (below) needs, from a page-path list -- once, not once per wikilink.

    `resolve_target_path()` used to take the raw `known_paths` list
    directly and re-derive this same index from scratch (re-running
    `unicodedata.normalize()` TWICE per candidate path, plus an
    `rsplit()`) on every single call -- and it's called once per wikilink
    found in a page's text, from render.py's render_wikilink/render_embed
    (once per link, per page render) and storage/local.py's
    get_backlinks()/get_link_graph() (once per link, of EVERY OTHER page
    being scanned -- i.e. once per link-in-page pair across the whole
    wiki). Since `known_paths` is identical across every one of those
    repeated calls within one render_page_html()/get_backlinks()/
    get_link_graph() call, redoing the full O(known_paths) scan-and-
    normalize for each link turned an already-accepted O(P) per-request
    cost (docs/SPEC.md's own explicit "O(전체 페이지 수)... POC 규모에서는
    문제 안 됨" sign-off) into O(P^2 x L) -- P pages times L average links
    per page (found auditing this in round 16: measured directly against
    a 1500-page/5-links-each fixture, a single ordinary `GET /wiki/{path}`
    view took 0.85s, with `resolve_target_path` alone responsible for
    22.5 million `unicodedata.normalize()` calls in that one request;
    growth was empirically quadratic, not linear -- 3x the pages produced
    ~24x the latency for `get_backlinks()`). Building this index once per
    outer call and reusing it across every link fixes the actual
    complexity bug without changing the "no persisted index, recompute on
    the fly" design SPEC commits to -- this is still recomputed fresh on
    every request, just once per request instead of once per link.

    Keys are the NFC-normalized forms of EVERY path suffix -- the full
    path, the basename, and every intermediate suffix between them, so
    `a/b/c/Meeting.md` contributes four keys (see the loop below for why,
    and `resolve_target_path` on why NFC, not plain `==`). This used to
    say "full paths AND basenames", with "a wikilink target has no folder
    component" as the reason; a wikilink target may name folders, and the
    loop directly below has indexed them since suffix resolution landed
    (SPEC §4.9, 2026-08-18) -- corrected in round 47. Values are the list
    of original, un-normalized paths from `known_paths` that map to that
    key (usually one, but Obsidian's
    own "same filename in more than one folder" tie case, GPC-185, can
    produce more than one -- `resolve_target_path` still picks
    deterministically via `min()` at lookup time, same as before).
    """
    index = TargetIndex()
    for p in known_paths:
        # EVERY path suffix, not just the basename and the full path.
        # Obsidian resolves `[[b/Deep]]` against `a/b/Deep.md`, and
        # `shortest_link_target()` needs the same forms available to it or
        # it has to jump from a bare name straight to the full path to
        # disambiguate -- correct, but needlessly long.
        #
        # Cost is bounded by nesting depth, not page count: a page at
        # depth d contributes d keys instead of 2, and this wiki's pages
        # sit at depth 1-3.
        parts = p.split("/")
        for i in range(len(parts)):
            index.setdefault(unicodedata.normalize("NFC", "/".join(parts[i:])), []).append(p)
    return index


def resolve_target_path(
    target: str,
    path_index: dict[str, list[str]],
    alias_index: AliasIndex = None,
) -> str | None:
    """Resolves a wikilink target to a real page path.

    The target may be a bare page name (`[[Meeting]]`), the full path, or
    any suffix in between (`[[c/Meeting]]` for `a/b/c/Meeting.md`) -- this
    summary used to say "a bare page name, no folder", which
    `test_an_intermediate_suffix_resolves` has contradicted since suffix
    resolution landed (SPEC §4.9); corrected in round 47.

    Obsidian resolves `[[Page Name]]` by filename, searching the whole
    vault. Ties (the same filename in more than one folder) resolve to
    whichever match sorts first — deterministic, but arbitrary; see the
    open decision in docs/SPEC.md §8 pending GPC-185. Returns None if
    nothing matches.

    `path_index` is a precomputed lookup structure from `build_target_index()`
    (above), not the raw page-path list -- see that function's own
    docstring for why (a real O(P^2 x L) performance bug this signature
    change fixes, not a style preference). Every caller builds the index
    ONCE (e.g. per page render, per get_backlinks()/get_link_graph() call)
    and passes the same index into every `resolve_target_path()` call that
    follows for that same known-paths snapshot.

    Compares under Unicode NFC normalization, not plain `==` -- unlike the
    case-insensitive-filesystem-aliasing question (GPC-191, a real,
    deliberately-deferred design tradeoff -- see storage/local.py's module
    docstring), two differently-*composed* representations of visually
    identical text (e.g. an NFD-normalized "café.md" some tool wrote vs.
    the NFC form someone types in a wikilink) aren't a meaningful
    distinction anyone would want preserved; comparing them as unequal
    strings is just a bug, not a design choice (found auditing this: two
    such strings can differ in Python code-point count and fail a plain
    `==` while looking byte-for-byte identical on screen). Normalizing
    only for the comparison -- `min(candidates)` still returns the
    original, un-normalized string from the index's values -- keeps this a
    pure matching fix with no risk of silently rewriting a real path.

    `.strip(_STRIP_CHARS)`, not a bare `.strip()` (round 24) -- see
    `_STRIP_CHARS`'s own module-level comment above.

    `alias_index` is the frontmatter-`aliases:` fallback (docs/SPEC.md §8),
    and it is a CALLABLE returning the index rather than the index itself
    -- that indirection is the whole design, not a style choice. Building
    an alias index means reading every page's frontmatter, whereas
    `path_index` needs only a path listing; making page rendering pay that
    unconditionally would be a real cost on the most-hit route in the app.
    Passing a thunk instead means the filename lookup above stays the fast
    path and the scan happens only for a target that filename resolution
    actually FAILED on -- which, for this wiki today, is close to never
    (the linkBrain import rewrote all 550 links into filename form). That
    is also what let this ship without settling the "should the index be
    cached?" question SPEC left open: there is nothing to cache, because
    in the common case nothing is built.

    Callers are expected to memoize the thunk across one request (see
    `render.build_markdown` / `LocalFileStorage.get_backlinks`), so a page
    with several unresolved targets scans once, not once per link -- the
    same once-per-request-not-once-per-link discipline `build_target_index`
    exists to enforce for the path side.

    Looked up by the alias string as declared, NOT via
    `normalize_wikilink_target()`: an alias is a name, not a filename. See
    `build_alias_index`.

    Last comes GitHub Wiki's `-`/space equivalence, after aliases because an
    alias is something an author declared. Being last, it can only turn a red
    link live, never re-point one that already resolves.
    """
    target = target.strip(_STRIP_CHARS)
    if not target:
        return None
    filename = unicodedata.normalize("NFC", normalize_wikilink_target(target))
    candidates = path_index.get(filename)
    if candidates:
        # An EXACT full-path match beats a suffix match -- Obsidian's
        # "longest match wins", and load-bearing once suffixes are indexed
        # (round: intermediate-suffix support). One page's full path can be
        # another's suffix: with `notes/Foo.md` and `a/notes/Foo.md` both
        # present, `[[notes/Foo]]` names the first EXACTLY while merely
        # ending the second, and a bare `min()` over the candidate list
        # picks `a/notes/Foo.md` -- silently pointing a fully-qualified
        # link at a different page than the one it spells out.
        #
        # `min()` still settles anything genuinely ambiguous (two pages
        # that only share a suffix), unchanged and deterministic, which is
        # GPC-185's open tie-break and not this function's to decide.
        for candidate in candidates:
            if unicodedata.normalize("NFC", candidate) == filename:
                return candidate
        return min(candidates)
    if alias_index is not None:
        alias_candidates = alias_index().get(unicodedata.normalize("NFC", target))
        if alias_candidates:
            return min(alias_candidates)
    if isinstance(path_index, TargetIndex):
        github_candidates = path_index.github.get(_github_key(filename))
        if github_candidates:
            return min(github_candidates)
    return None


def resolve_link_parts(
    target: str,
    heading: str,
    display: str,
    path_index: dict[str, list[str]],
    alias_index: AliasIndex = None,
) -> tuple[str | None, str, str]:
    """`(path, heading, label)` of `[[target#heading|display]]`.

    Obsidian writes `[[Page|text]]`, GitHub Wiki `[[text|Page]]`. The Obsidian
    reading wins whenever it names a page; only when it does not, and the other
    half does, is the link read the GitHub way.
    """
    written = f"{target}#{heading}" if heading else target
    resolved = resolve_target_path(target, path_index, alias_index)
    if resolved is None and display:
        page, _, page_heading = display.partition("#")
        swapped = resolve_target_path(page, path_index, alias_index)
        if swapped is not None:
            return swapped, page_heading.strip(_STRIP_CHARS), written
    return resolved, heading, display or written


def resolve_link(link: WikiLink, path_index: dict[str, list[str]], alias_index: AliasIndex = None) -> str | None:
    """The page an extracted link opens, by the rule the renderer uses."""
    if link.is_embed:
        return resolve_target_path(link.target, path_index, alias_index)
    return resolve_link_parts(link.target, link.heading or "", link.display or "", path_index, alias_index)[0]


def resolve_asset_path(target: str, asset_index: dict[str, list[str]]) -> str | None:
    """Resolves an attachment embed target (`![[diagram.png]]`) to a real Vault path.

    The page-side twin of `resolve_target_path()`, and deliberately sharing
    its index builder: `build_target_index()` indexes every path suffix and
    knows nothing about `.md`, so it takes an attachment list unchanged.
    Two index builders that had to agree on suffix semantics is exactly the
    drift this wiki keeps paying for (see `IMAGE_EXTENSIONS`, one definition,
    three consumers).

    Why an embed needs resolving at all: the renderer used to build
    `/assets/<target>` from the literal target text, which works only while
    every attachment sits at the Vault root. SPEC section 4.10 D1 puts them
    under `attachments/`, and Obsidian's default link style is "shortest path
    when possible" -- so the file on disk is `attachments/diagram.png` while
    the text everyone actually writes, and that Obsidian itself renders, is
    `![[diagram.png]]`. Without this the picture shows in Obsidian and 404s
    on the web, which is the one failure mode the Obsidian-compatibility rule
    exists to prevent.

    Three outcomes, and the third is the point:

    - an exact full-path match wins outright, same as pages -- one file's
      full path can be another's suffix, so `![[notes/logo.png]]` must name
      the file it spells out rather than merely ending some deeper one;
    - a single suffix match resolves, which is the ordinary case;
    - MORE THAN ONE match resolves to nothing, whether they tie on the suffix
      or on the full path itself. Pages fall back to `min()` here (GPC-185's
      open tie-break, which `WikiStorage.ambiguous_targets()` reports);
      attachments deliberately do not (SPEC section 4.10 D4). A wrongly-picked page is something a
      reader can notice -- they are reading text that says the wrong thing.
      A wrongly-picked image is a picture that is simply, silently wrong,
      with no red link and nothing for `check_links` to say. Refusing is the
      only outcome that cannot be quietly incorrect.

    Compares under NFC, and returns the original un-normalized path, for the
    same reasons `resolve_target_path()` does.

    Returns None when nothing matches, which the renderer treats as "keep
    today's literal path" rather than as an error -- making an unresolved
    attachment VISIBLE is a separate step, and one that belongs to
    `check_links`/the graph rather than to a silent change in rendering.
    """
    key, candidates = asset_candidates(target, asset_index)
    if not candidates:
        return None
    # An exact full-path match wins outright -- while there is ONE of them.
    # Two paths can both match a key exactly and still be different files: an
    # NFC and an NFD spelling of one name coexist on a composition-preserving
    # filesystem, which is this app's deployment target, and `orphaned_assets`
    # keeps a list per normalized form for that reason. Returning the first of
    # them was this ladder skipping its own last rung -- the SILENT PICK D4
    # exists to forbid, reached through a spelling rather than through two
    # folders. A page embedding `![[cafe.png]]` got an `<img>` for whichever
    # of the two files happened to come first, with nothing anywhere saying a
    # choice had been made.
    exact = [candidate for candidate in candidates if unicodedata.normalize("NFC", candidate) == key]
    if len(exact) == 1:
        return exact[0]
    if not exact and len(candidates) == 1:
        return candidates[0]
    return None


#: The destination of an ordinary markdown link or image -- `](dest)`, with the
#: optional `<...>` wrapper CommonMark allows. Deliberately loose about what
#: follows: this is used to decide that a file is IN USE, and over-matching
#: only ever keeps a file alive.
#: Two alternatives because CommonMark's `<...>` form is the one that may
#: contain SPACES -- and a filename with a space is ordinary for an attachment
#: someone dropped in from Finder, so collapsing the two would truncate exactly
#: the destinations most likely to name a real file.
#: `{0,400}` rather than `*` on the angle-bracket branch, and it is not a
#: style choice. Unbounded, that alternative scans to end-of-line looking for a
#: `>` at EVERY `](` in the text before failing over to the bare form -- so a
#: line of repeated `](<` costs O(n^2): measured 0.04s at 6KB, 4.7s at 48KB,
#: which on this module's own 20MB content ceiling is hours of CPU inside an
#: unauthenticated GET. This module's header already records a round-13 fix for
#: the same shape of bug; this is that lesson being re-learned. 400 is
#: `_MAX_PATH_BYTES`: a destination longer than the storage layer will accept
#: cannot name a real file, so nothing reachable is lost by refusing to look.
_MARKDOWN_DESTINATION_RE = re.compile(r"\]\(\s*(?:<([^>\n]{0,400})>|([^\s<>()]+))")

#: URL prefix `routers/assets.py` serves the vault under.
_ASSET_URL_PREFIX = "/assets/"

#: The attributes a rendered page uses to reach a file: `src` on img/video/
#: audio, `data` on the PDF object, and `href` -- which is NOT only the PDF
#: object's fallback link. It is the sole cover for an ordinary markdown LINK
#: to an attachment (`[spec](/assets/a/doc.pdf)`), including the reference-style
#: form whose definition carries no `](` for the raw-text net to find.
_HTML_URL_ATTR_RE = re.compile(r'(?:src|href|data)="([^"]*)"')


def extract_asset_embed_targets(content: str) -> set[str]:
    """Every `![[file.ext]]` attachment target in RAW content, masking nothing.

    A deliberately blunter twin of `extract_wikilinks()`, and used only by
    orphan detection. The careful masking that function does -- splitting off
    frontmatter (round 26), blanking footnote DEFINITIONS (round 44), skipping
    code spans and `%%comments%%` -- is right for its own callers, where a
    false positive means a phantom graph edge or a spurious warning. It is
    wrong here, where a false NEGATIVE deletes a file.

    One of those masks still hides a reference that is genuinely live: a
    frontmatter `banner:` property is ordinary Obsidian-plugin usage even though
    the web view does not render it. The footnote mask used to be a second one
    -- mistune parses the inline content of a footnote definition and renders an
    embed there normally, so `[^src]: chart: ![[chart.png]]` displayed the image
    while `extract_wikilinks()` saw an empty line -- and this paragraph said so
    until round 47 gave `_scan_real_content()` a second pass over exactly those
    spans (`_scan_footnote_definitions()`). That extractor now finds the embed;
    what remains is the narrower case of a definition's continuation block
    indented 4+ spaces after a blank line, which `_mask_indented_code_blocks()`
    reads as code because mistune dedents a definition's text before block-
    parsing it and that function cannot know. This one is unaffected either way,
    which is the point of masking nothing.

    Counting an embed inside a fenced code block too -- a documentation page
    quoting `![[example.png]]` keeps that file alive -- is the same trade taken
    knowingly. The cost is one file that stays; the cost of the other direction
    is one file that goes.

    Extension-filtered by `EMBEDDABLE_EXTENSIONS`, so a note transclusion
    `![[Some Page]]` is not mistaken for an attachment.

    Targets come from `link_parts()`, the same reader the renderer and
    `extract_wikilinks()` use, so a display pipe escaped for a table cell
    (`![[logo.png\\|label]]`) is still recognised as the attachment it
    renders as. Before that was shared, the escape stayed in the name, the
    name stopped ending in an embeddable extension, and the file this
    function exists to keep alive was reported orphaned.
    """
    return {
        target
        for match in _WIKILINK_RE.finditer(content)
        if match.group("embed") and (target := link_parts(match)[0]).lower().endswith(EMBEDDABLE_EXTENSIONS)
    }


def extract_asset_urls(content: str) -> set[str]:
    """Asset paths named by ordinary markdown syntax in RAW page text.

    A cheap safety net, no longer the primary answer. `extract_rendered_asset_urls()`
    below is, because it reads what the page actually emits rather than guessing
    which spellings of a link the parser will accept -- a guess this file lost
    three times running (reference-style definitions, collapsed references,
    balanced parentheses, table cells, deeply nested lists).

    Kept anyway because it is nearly free and can only ADD references, and the
    one direction orphan detection must never fail in is losing one. It also
    covers text the renderer deliberately does NOT emit -- a destination inside
    a fenced code block -- which is over-retention, and over-retention is the
    harmless direction here.
    """
    return {normalized for dest in _regex_destinations(content) if (normalized := _as_vault_path(dest))}


def _as_vault_path(dest: str) -> str | None:
    """A link destination reduced to the vault-relative path it names, or None."""
    dest = dest.split("#", 1)[0].split("?", 1)[0]
    if not dest or "://" in dest or dest.startswith(("mailto:", "data:", "//")):
        return None
    if dest.startswith(_ASSET_URL_PREFIX):
        dest = dest[len(_ASSET_URL_PREFIX) :]
    dest = dest.removeprefix("./").lstrip("/")
    return unicodedata.normalize("NFC", unquote(dest)) if dest else None


def extract_rendered_asset_urls(html: str, page_path: str) -> set[str]:
    """Asset paths the RENDERED page actually asks a browser to fetch.

    The answer to "is this attachment in use" is not a question about markdown
    syntax; it is a question about what the reader's browser requests. Reading
    the rendered output asks exactly that, and it is the only formulation that
    does not need updating every time the renderer learns a new spelling --
    which is what four review rounds and eleven distinct data-loss paths
    established the hard way. Reference-style images, collapsed references,
    balanced parens, table cells, deeply nested lists and any future syntax all
    arrive here as a plain `src` attribute.

    Resolution follows the browser, because the browser is what decides whether
    a URL reaches `/assets/*`:

    - relative destinations resolve against the page's own URL, `/wiki/<path>`,
      so `../assets/x.png` from a root page really does reach the asset route
      while the same text from a nested page does not -- and one that climbs
      PAST the root clamps there, as a browser does, rather than being dropped;
    - a URL carrying a scheme or host is NOT discarded as external. Its path is
      taken and checked like any other. This layer cannot know its own
      hostname, so `https://anywhere/assets/x.png` counts as a reference it
      probably is not -- deliberately, because the alternative direction
      deletes files, and "copy image address" pastes exactly this shape;
    - percent-encoding is undone AFTER the prefix test as well as before it,
      since `/assets%2Fa%2Fx.png` is served but does not look like `/assets/`
      until it is decoded. Exactly ONE decode reaches the filename either
      way, matching the single decode the ASGI server performs on
      `scope["path"]` before the route ever sees it -- found auditing this in
      round 47: the pre-decoded candidate had its remainder decoded a second
      time, so `/assets%2Freport%2520final.png` (which really does serve
      `report%20final.png`, a shape a browser "save as" produces routinely)
      resolved to `report final.png` and the displayed attachment was
      reported as an orphan. A false negative here deletes a file that has no
      version history (docs/SPEC.md §4.10 D10).

    Attribute values are HTML-unescaped first: the renderer escapes `&` into
    `&amp;`, and a path compared without undoing that matches nothing.
    """
    # A base WITH an authority, even though the host is thrown away two lines
    # later. Without one, `urljoin` does not apply RFC 3986 section 5.2.4's rule
    # that leftover `..` segments are discarded: `/wiki/p.md` + `../../a/x.png`
    # yields the RELATIVE `a/x.png`, which then fails the `/assets/` test and the
    # file is called an orphan. A browser clamps at the root and fetches it.
    # Measured across depths; the dummy host makes every one of them agree.
    base = f"http://wiki.invalid/wiki/{page_path}"
    found: set[str] = set()
    for raw in _HTML_URL_ATTR_RE.findall(html):
        path = urlsplit(urljoin(base, unescape(raw))).path
        # `still_encoded` says whether this candidate has already spent its
        # one decode getting here -- see the docstring's third bullet.
        for candidate, still_encoded in ((path, True), (unquote(path), False)):
            if candidate.startswith(_ASSET_URL_PREFIX):
                rest = candidate[len(_ASSET_URL_PREFIX) :]
                rest = (unquote(rest) if still_encoded else rest).lstrip("/")
                if rest:
                    found.add(unicodedata.normalize("NFC", rest))
                break
    return found


def _regex_destinations(content: str) -> set[str]:
    """The old text match, kept as the other half of a UNION with the parser.

    Not redundancy for its own sake: a union can only ever over-retain, and the
    one direction this function must never fail in is losing a reference. If a
    future mistune release changes its AST shape, or a construct this app's own
    plugins introduce never reaches the plain parser, the text match still sees
    the ordinary `](...)` form.
    """
    found: set[str] = set()
    for match in _MARKDOWN_DESTINATION_RE.finditer(content):
        dest = match.group(1) if match.group(1) is not None else match.group(2)
        found.add(dest)
    return found


def asset_candidates(target: str, asset_index: dict[str, list[str]]) -> tuple[str, list[str]]:
    """Every attachment an embed target COULD name, plus the key it looked up under.

    Split out of `resolve_asset_path()` because two callers ask genuinely
    different questions of the same index and must not answer them with two
    copies of the key computation:

    - the renderer asks "WHICH ONE file is this?", and refuses to guess when
      more than one qualifies (SPEC section 4.10 D4);
    - orphan detection asks "could ANYTHING here be what this points at?",
      and must count every candidate.

    The difference is not a subtlety. If orphan detection reused the renderer's
    answer, an ambiguous `![[dup.png]]` would resolve to nothing and report BOTH
    `a/dup.png` and `b/dup.png` as unreferenced -- a list a person reads as
    "safe to delete" naming two files a page is actively using. Refusing to
    choose is right for rendering and catastrophic for deletion.

    Returns `("", [])` for a target that is empty once stripped.
    """
    target = target.strip(_STRIP_CHARS)
    if not target:
        return "", []
    key = unicodedata.normalize("NFC", target)
    return key, list(asset_index.get(key) or ())


#: Characters a wikilink target cannot contain without changing what the
#: link MEANS: `#` starts the heading part, `|` starts the display part,
#: and `[`/`]` end the link outright (see `_WIKILINK_RE`). A page path is
#: allowed to contain them -- `_normalize_rel_path()` only rejects control
#: characters -- so `retarget_wikilinks()` has to refuse rather than emit a
#: link that silently parses as something else.
_WIKILINK_HOSTILE_CHARS = "#|[]"


def shortest_link_target(path: str, path_index: dict[str, list[str]]) -> str:
    """The shortest way to write `[[path]]` that names it unambiguously --
    or, where no spelling of it does, the full path.

    Obsidian's "Shortest path when possible" rule -- its default, and its
    answer to same-basename collisions. A link is written bare
    (`[[Meeting]]`) while that name belongs to exactly one page, and gains
    leading path (`[[projects/Meeting]]`) when it does not. Obsidian never
    warns about an ambiguous link; it prevents one from being written, and
    the loop below is that prevention -- for the collisions it CAN prevent.
    The closing paragraphs are the ones it cannot, where the fallback
    emits a name that owns more than one page because no name owns fewer.

    The test is "does this candidate name exactly one page", NOT "does it
    happen to resolve to the right one". Those differ precisely in the case
    that matters: with two `Meeting.md` pages, a bare `[[Meeting]]`
    currently resolves to whichever sorts first, so for THAT page the
    resolve-based test would accept the bare form -- and then deleting its
    rival silently re-points every such link at the other page. Requiring
    the name to be unambiguous qualifies both, which is what Obsidian
    writes and what keeps a link meaning one thing over time.

    "Qualifies both" holds only while both pages HAVE a longer spelling.
    This paragraph used to state it flatly; corrected in round 47 after
    measuring it. `Meeting.md` sitting beside `projects/Meeting.md` has no
    longer spelling -- its full path IS the basename -- so it falls through
    to the fallback and gets bare `Meeting`, and deleting it really does
    re-point that link at `projects/Meeting.md`. Obsidian writes bare
    `[[Meeting]]` there too, for the same reason: there is nothing else to
    write.

    Why this is load-bearing rather than cosmetic: a bare ambiguous name
    does not produce a BROKEN link, it produces a WORKING link to the wrong
    page. There is no red link to notice and nothing for `check-links` to
    report; the reader simply arrives somewhere else.

    EVERY path suffix is tried, shortest first -- the basename, then each
    intermediate suffix (`[[c/Meeting]]` for `a/b/c/Meeting.md`), then the
    full path -- because `build_target_index()` indexes every one of them
    and `resolve_target_path()` resolves every one of them. This paragraph
    used to say the opposite (two candidates only, an intermediate suffix
    "resolves to nothing here", and widening the index as unpaid future
    work); the index was widened on 2026-08-18, SPEC §4.9, and the claim
    was corrected in round 47. `test_shortest_link_target_uses_an_
    intermediate_suffix_when_that_is_enough` and
    `test_an_intermediate_suffix_resolves` pin both halves.

    The `.md` suffix is dropped from the returned text, matching how these
    links are normally written; `retarget_wikilinks()` puts it back when
    the link it replaces had one.

    THE FALLBACK (the last line, and the round-47 finding that documented
    it -- it carried no comment at all). The loop can find nothing, and the
    full path is then returned WITHOUT the uniqueness test above,
    deliberately. That test is SUFFICIENT, not necessary: the full path is
    still the right answer everywhere it can be, for a reason that lives in
    the OTHER function. `resolve_target_path()` gives an exact full-path
    match precedence over a suffix match (SPEC §4.9), so a full path names
    its own page even when a DEEPER page ends with it -- with `notes/Foo.md`
    and `a/notes/Foo.md` the key `notes/Foo.md` owns two paths, no spelling
    of the first page is unique, and `[[notes/Foo]]` still names it exactly,
    and keeps naming it if that rival is deleted or new ones appear. This is
    not an exotic branch: any page whose full path is another's suffix
    reaches it, which in a nested vault is a double-digit percentage of
    pages (measured: ~18% of paths over 20k random path sets, depths 0-2,
    and ZERO of them failed to resolve back to their own page). SPEC §4.13
    says the same thing from the reporting side -- a full path with ONE
    exact match is structurally unambiguous, which is why
    `ambiguous_targets()` does not report it. That coupling is load-bearing:
    reducing `resolve_target_path()`'s candidate handling back to a bare
    `min()` would silently break this fallback in every collision case.

    The one case it leaves is two paths that NFC-normalize to the same
    string -- an NFC and an NFD spelling of one name, both real files on a
    composition-preserving filesystem (ext4, this app's deployment target;
    `WikiStorage.ambiguous_targets()` models exactly this and
    `resolve_asset_path()` refuses it, SPEC §4.10 D4). There the promise
    above is false, and no return value could keep it: `build_target_index()`
    NFC-normalizes every key and `resolve_target_path()` NFC-normalizes the
    target, so EVERY spelling of either twin -- bare or full, NFC or NFD --
    resolves to whichever one comes first in index order (measured: all four
    spellings, one winner; and `sorted()` does not settle which, since NFD
    sorts first for Latin but NFC does for 34 characters including Greek
    tonos and `Ё`). Returning the full path rather than raising is the
    deliberate choice for the sole caller: `_rewrite_backlinks()` catches
    `ValueError` per page, so raising would abandon the rewrite for EVERY
    page linking to the moved one, leaving them all on a name that no longer
    exists -- and the move did not create the ambiguity, since every
    pre-existing link to that name already resolved by index order.
    `ambiguous_targets()` is the surface that reports it. Unlike the
    `_WIKILINK_HOSTILE_CHARS` refusal in `retarget_wikilinks()`, the text
    emitted here does not MISPARSE; it parses correctly and lands on a page
    with the same visible name.
    """
    parts = path.split("/")
    for i in range(len(parts) - 1, -1, -1):
        candidate = "/".join(parts[i:])
        owners = path_index.get(unicodedata.normalize("NFC", normalize_wikilink_target(candidate)))
        if owners == [path]:
            return candidate[:-3] if candidate.lower().endswith(".md") else candidate
    # No spelling names this page alone. The full path anyway, un-tested --
    # see "THE FALLBACK" above: `resolve_target_path()`'s exact-full-path
    # precedence makes it correct except for NFC/NFD twins, where nothing
    # would be.
    return path[:-3] if path.lower().endswith(".md") else path


def _retarget_markdown_link(
    m: re.Match[str], old_path: str, new_name: str, path_index: dict[str, list[str]], alias_index: AliasIndex
) -> tuple[int, int, str] | None:
    """`(start, end, text)` pointing one `[text](Page)` at `new_name`, or None."""
    group = "angle" if m.group("angle") is not None else "bare"
    page = markdown_link_target(m.group(group))
    if (
        page is None
        or markdown_link_stays_relative(page[0], path_index)
        or resolve_target_path(page[0], path_index, alias_index) != old_path
    ):
        return None
    if page[0].lower().endswith(".md"):
        new_name += ".md"
    # Only what would end or re-split the destination is encoded, so Korean names stay readable.
    new_name = re.sub(r"[\s()<>%#?\\]", lambda c: quote(c[0], safe=""), new_name)
    start = m.start(group)
    return start, start + len(m.group(group).partition("#")[0]), new_name


def _retarget_github_pipe_link(
    m: re.Match[str], old_path: str, new_name: str, path_index: dict[str, list[str]], alias_index: AliasIndex
) -> tuple[int, int, str] | None:
    """The same for `[[text|Page]]`, GitHub's operand order (`resolve_link_parts()`)."""
    shown = (m.group("display") or "").partition("#")[0]
    page = shown.strip(_STRIP_CHARS)
    if not page or resolve_target_path(page, path_index, alias_index) != old_path:
        return None
    if page.lower().endswith(".md"):
        new_name += ".md"
    start = m.start("display") + len(shown) - len(shown.lstrip(_STRIP_CHARS))
    return start, start + len(page), new_name


def retarget_wikilinks(  # noqa: C901 -- one branch per link form
    content: str,
    *,
    old_path: str,
    new_path: str,
    path_index: dict[str, list[str]],
    link_index: dict[str, list[str]] | None = None,
    alias_index: AliasIndex = None,
) -> tuple[str, int]:
    """Rewrites every `[[wikilink]]` and `[text](Page)` in `content` that
    resolves to `old_path` so it points at `new_path` instead. Returns the new
    content and how many links changed.

    For `move_page()`. Only the TARGET is touched -- the `!` embed marker,
    the `#heading` part, the `|display` text and every byte outside the
    target span are preserved exactly, including whitespace inside the
    brackets (`[[ Old ]]` stays spaced). Nothing else in the page moves.

    Built on `_scan_real_content()`, the same scanner `extract_wikilinks()`
    uses, rather than a bare regex sweep -- so a `[[link]]` inside a code
    span, a fenced block, a `%%comment%%` or a math span is left alone,
    exactly as those are not counted as links anywhere else in this app. A
    naive `str.replace()` would corrupt a page that DOCUMENTS the old link
    (this wiki has such pages), which is precisely the content most likely
    to mention a page by name.

    Frontmatter is not scanned, for the same reason `extract_wikilinks()`
    does not scan it (see there): a wikilink-shaped string in a frontmatter
    property is never rendered as a link, so it is not a link this function
    is entitled to rewrite -- and `get_backlinks()`, which is what decides
    WHICH pages get handed to this function, does not count it either.

    Alias links are deliberately NOT rewritten. `alias_index` must describe the
    wiki AFTER the move, where an alias leads to `new_path` and so does not
    match `old_path`; without it, `[[System Overview]]` would look like GitHub's
    spelling of `System-Overview.md` and be rewritten. A link written as an alias (`[[System Overview]]` reaching
    `System-Overview.md` through its frontmatter `aliases:`) keeps working
    across a move untouched -- the alias travels with the page -- and
    rewriting it into a filename would destroy the author's chosen wording
    to fix a link that was never broken.

    The replacement preserves whether the author wrote the `.md` suffix:
    `[[Old]]` becomes `[[New]]`, `[[Old.md]]` becomes `[[New.md]]`. Both
    resolve identically; which one a page uses is the author's, and a move
    is not the moment to normalize it.

    The replacement is the SHORTEST form that still resolves to
    `new_path` -- `shortest_link_target()`, i.e. Obsidian's "Shortest path
    when possible". Usually that is the bare basename, so a link from
    another folder keeps working and moving a page between folders without
    renaming it changes no link text at all. When the destination's
    basename is ambiguous it is qualified instead (`[[projects/Meeting]]`),
    which is the case that makes this load-bearing rather than cosmetic:
    writing a bare ambiguous name produces a link that WORKS and points at
    the wrong page, with no red link to notice.

    `link_index` is the index those replacements are chosen against, and
    defaults to `path_index`. `move_page()` passes them separately on
    purpose: `path_index` has to contain the page's OLD path (that is what
    the links being rewritten still resolve to, and without it nothing
    matches), while the replacement must be chosen against the pages that
    really exist AFTER the move -- otherwise the departed path counts as a
    rival for its own name and every move between folders needlessly
    qualifies every link.

    This writer honours `link_parts()`' table-pipe escape in BOTH
    directions -- it preserves the one an author typed and doubles one the
    destination's own name ends in (see the comment at the edit site). It
    said only the first for one round, which meant a move onto a page whose
    name ends in a backslash silently rewrote an aliased link into one that
    named a different page.

    Raises `ValueError` if the new basename contains a character that would
    change how the link parses (see `_WIKILINK_HOSTILE_CHARS`). Writing
    `[[C#.md]]` would silently become a link to `C` with the heading `.md`
    -- a link that reads fine and points somewhere else. Refusing loudly is
    the only honest option; the caller can still move the page without
    rewriting links.
    """
    bom = "﻿" if content.startswith("﻿") else ""
    stripped = content.removeprefix("﻿")
    _frontmatter, body = split_frontmatter(content)
    # `split_frontmatter()` returns a literal suffix of the BOM-stripped
    # content (`content[m.end():]`, or the whole thing when there is no
    # frontmatter), so this offset is exact rather than a search.
    offset = len(stripped) - len(body)

    new_name_bare = shortest_link_target(new_path, link_index if link_index is not None else path_index)
    if any(ch in new_name_bare for ch in _WIKILINK_HOSTILE_CHARS):
        raise ValueError(
            f"cannot rewrite links to {new_path!r}: a wikilink to this name would not parse "
            f"(it contains one of {_WIKILINK_HOSTILE_CHARS!r})",
        )
    new_name = f"{new_name_bare}.md"

    edits: list[tuple[int, int, str]] = []
    for item in _scan_real_content(body):
        if item[0] == "text":
            continue
        m = item[1]
        if item[0] == "mdlink":
            edit = _retarget_markdown_link(m, old_path, new_name_bare, path_index, alias_index)
            if edit is not None:
                edits.append((edit[0] + offset, edit[1] + offset, edit[2]))
            continue
        raw = m.group("target")
        target = link_parts(m)[0]
        if not target:
            continue
        resolved = resolve_target_path(target, path_index, alias_index)
        if resolved is None and not _embed_marker_is_live(body, m):
            edit = _retarget_github_pipe_link(m, old_path, new_name_bare, path_index, alias_index)
            if edit is not None:
                edits.append((edit[0] + offset, edit[1] + offset, edit[2]))
        if resolved != old_path:
            continue
        if is_asset_embed(WikiLink(target=target, heading=None, display=None, is_embed=_embed_marker_is_live(body, m))):
            # An `![[file.ext]]` attachment embed is not a link to a page,
            # and this was the one consumer of the scan that did not say so
            # -- found auditing this in round 48. `get_backlinks()`,
            # `get_link_graph()` and `unresolved_links()` all skip it with
            # the same `is_asset_embed()` call; here `resolve_target_path()`
            # appends `.md` to the embed's target, so an embed of
            # `report.xlsx` resolved to the page `report.xlsx.md` whenever
            # such a page existed -- the shape `get_backlinks()`'s own
            # comment names -- and moving that page rewrote the live
            # attachment embed to `![[Report notes]]`, which transcludes the
            # moved page's whole body where the reader had a download and a
            # preview, and orphans the attachment. The renderer settles who
            # is right: `render._asset_embed_element` dispatches on the
            # EXTENSION first, so `![[report.xlsx]]` is unambiguously an
            # attachment on screen no matter what page shares its name.
            continue
        # Whitespace inside the brackets is the author's; only the name
        # between it is this function's business -- and it is sliced out of
        # `stripped`, the byte-for-byte original, not out of `raw`. `raw`
        # comes from the scanner's LINE-ENDING-CANONICAL view (see
        # `_crlf_canonical()`, round 47), where the `\r` of a CRLF pair is a
        # space; both characters are in `_STRIP_CHARS`, so the two agree on
        # the LENGTHS below, but writing `raw`'s copy back would rewrite an
        # author's `\r` as a space on a page this function only meant to
        # retarget.
        # `trail_len` is the REMAINDER, not `len(raw) - len(raw.rstrip())`,
        # and that is what writes GFM's table-pipe escape back. When
        # `link_parts()` removed the backslash of a `[[Old\\|shown]]` the
        # target span still ENDS in that backslash, so measuring the tail as
        # trailing whitespace alone dropped it -- rewriting the cell to
        # `[[New\|shown]]`, an unescaped pipe, which does not split the cell
        # but starts a new one (see AGENTS.md's gotcha). Subtracting the
        # lead and the target from `raw` keeps whatever is left, escape
        # included, and is identical to the old expression whenever there is
        # no escape to keep.
        lead_len = len(raw) - len(raw.lstrip(_STRIP_CHARS))
        trail_len = len(raw) - lead_len - len(target)
        target_start = m.start("target") + offset
        target_end = m.end("target") + offset
        lead = stripped[target_start : target_start + lead_len]
        trail = stripped[target_end - trail_len : target_end]
        replacement = new_name if target.lower().endswith(".md") else new_name_bare
        # ...and the same rule applied to the name being written IN, which
        # for one round only the `trail` above honoured -- found auditing
        # this in round 54. Writing the author's escape back and APPLYING the
        # escape rule to the destination are the same sentence read from two
        # ends, and `link_parts()` reads only whichever backslash ends up
        # abutting the pipe: it cannot tell the destination's own last
        # character from an escape. A page name may end in one --
        # `_WIKILINK_HOSTILE_CHARS` is `#|[]` and `_normalize_rel_path()`
        # rejects only control characters, so `New\` is a page this storage
        # accepts and `shortest_link_target()` duly returns it -- and dropped
        # verbatim it BECAME the escape: `[[Old|shown]]` was rewritten to
        # `[[New\|shown]]`, read back as the page `New`, i.e. a move emitting
        # a red link beside the very page it was following (measured through
        # `move_page(..., rewrite_links=True)`). Doubling it is what
        # `link_parts()`' own "exactly one comes off" leaves intact. Only
        # when `trail` is EMPTY: a non-empty tail is the author's, it is what
        # actually abuts the pipe, and it already round-trips.
        if not trail and replacement.endswith("\\") and m.group("display") is not None and m.group("heading") is None:
            replacement += "\\"
        edits.append((target_start, target_end, lead + replacement + trail))

    # Applied right to left so each span's offsets stay valid as earlier
    # ones are still unedited. Sorted, because a wikilink inside a markdown
    # link's label is found after the link whose destination follows it.
    out = stripped
    for start, end, replacement in sorted(edits, reverse=True):
        out = out[:start] + replacement + out[end:]
    return bom + out, len(edits)


def unique_id(candidate: str, used_ids: set[str], counters: dict[str, int] | None = None) -> str:
    """Returns `candidate`, or `candidate` suffixed `_1`, `_2`, ... until the
    result isn't already in `used_ids` — then adds that result to the set.

    Shared by render.py's heading-id generator and blockref.py's block-id
    assignment (both mint `id` attributes into the same HTML document, via
    a `used_ids` set threaded through both — see render.py's `build_markdown`
    for how). This mirrors `mistune.toc._unique_id` (an underscore-prefixed,
    so not-meant-to-be-imported, internal of the mistune package we already
    depend on the *public* behavior of via `add_toc_hook`) rather than a
    naive "count how many times this exact base string has been seen"
    counter: a per-base counter cannot detect that an *explicit* literal id
    (e.g. a block reference someone wrote as `^step_1`) collides with a
    *generated* one (e.g. a second `## Step` heading's auto-suffixed
    `step_1`) — those are different counter keys ("step_1" vs "step") that
    the counter approach never cross-checks, so it can itself mint a
    genuine duplicate id. Checking the literal candidate string against the
    full set of ids already used, unconditionally, closes that gap.

    `counters`, if given, is an optional per-base "next suffix index to try"
    cache -- shared and mutated across repeated calls for the SAME
    `candidate` base string, the same way `used_ids` is. Without it (the
    original behavior, still exactly correct, just slower), every call
    restarts the search at `_1` and re-scans every previously-generated
    suffix for that base string before finding a free one: n headings that
    all slugify to the identical base string do sum(1..n) = O(n^2) total
    lookups across the whole render, not O(n) (found auditing this in
    round 17 -- a real, measured pathology, not theoretical: 1000 headings
    sharing one slug took 1.45s, 8000 took 35.45s -- and this is ordinary
    content, e.g. a changelog page with many "## Update" sections or many
    paragraphs sharing the same `^note`-style block-id marker, not an
    adversarial input). `counters[candidate]` remembers where the LAST
    successful search for that base left off, so the next call resumes
    from there instead of restarting at 1 -- collapsing the common case to
    O(1) amortized per call. This does NOT weaken the explicit-literal-id
    correctness guarantee above: every candidate suffix is still checked
    against the full `used_ids` set before being accepted, `counters` only
    picks where to START looking, never skips a real collision check.
    """
    if candidate not in used_ids:
        used_ids.add(candidate)
        return candidate
    i = counters.get(candidate, 1) if counters is not None else 1
    while True:
        attempt = f"{candidate}_{i}"
        if attempt not in used_ids:
            used_ids.add(attempt)
            if counters is not None:
                counters[candidate] = i + 1
            return attempt
        i += 1
