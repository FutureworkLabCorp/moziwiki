"""Tests for moziwiki.markup: frontmatter, wikilink/tag extraction, path resolution."""

import re
import time
import unicodedata
from urllib.parse import unquote

import pytest

from moziwiki import markup
from moziwiki.markup import (
    build_target_index,
    extract_tags,
    extract_wikilinks,
    normalize_wikilink_target,
    page_url,
    resolve_target_path,
    split_frontmatter,
    unique_id,
)


def test_normalize_wikilink_target_appends_md_once():
    assert normalize_wikilink_target("Missing") == "Missing.md"
    assert normalize_wikilink_target("Missing.md") == "Missing.md"


def test_normalize_wikilink_target_md_suffix_check_is_case_insensitive():
    assert normalize_wikilink_target("Page.MD") == "Page.MD"  # already "has" the extension, not doubled


def test_split_frontmatter_extracts_yaml_and_strips_it():
    content = "---\ntitle: Hello\ntags: [a, b]\n---\n# Body\n"
    meta, body = split_frontmatter(content)
    assert meta == {"title": "Hello", "tags": ["a", "b"]}
    assert body == "# Body\n"


def test_split_frontmatter_no_block_returns_unchanged():
    content = "# Just a heading\n"
    meta, body = split_frontmatter(content)
    assert meta == {}
    assert body == content


def test_split_frontmatter_bare_thematic_break_is_not_mistaken_for_frontmatter():
    # A lone "---" with no closing "---" is a valid CommonMark thematic
    # break, not frontmatter -- must be left alone.
    content = "---\nSome text after a horizontal rule, no closing marker.\n"
    meta, body = split_frontmatter(content)
    assert meta == {}
    assert body == content


def test_split_frontmatter_strips_a_leading_bom_before_matching():
    # Regression test for a confirmed round-12 audit finding: a leading
    # UTF-8 BOM (U+FEFF -- common from Windows editors like Notepad,
    # PowerShell's default Out-File/Set-Content encoding, or Excel/Office
    # "Save As UTF-8") defeated _FRONTMATTER_RE's `\A---` anchor outright,
    # silently discarding the whole frontmatter block. LocalFileStorage
    # reads pages with read_text(encoding="utf-8"), not "utf-8-sig", so a
    # BOM survives verbatim into `content` rather than being stripped on
    # load.
    content = "\ufeff---\ntitle: Hello\ntags: [a, b]\n---\nBody\n"
    meta, body = split_frontmatter(content)
    assert meta == {"title": "Hello", "tags": ["a", "b"]}
    assert body == "Body\n"


def test_split_frontmatter_bom_with_no_frontmatter_block_is_still_stripped():
    # Regression guard: even when there's no frontmatter block at all, the
    # BOM itself shouldn't leak into the returned body -- it's meaningful
    # only as a stream-encoding marker, never real page content.
    content = "\ufeff# Just a heading\n"
    meta, body = split_frontmatter(content)
    assert meta == {}
    assert body == "# Just a heading\n"


def test_split_frontmatter_non_mapping_yaml_is_not_frontmatter():
    # "---\n- a\n- b\n---\n" parses as a YAML list, not a mapping; Obsidian
    # properties are always key: value, so this shouldn't be treated as
    # frontmatter either.
    content = "---\n- a\n- b\n---\nBody\n"
    meta, body = split_frontmatter(content)
    assert meta == {}
    assert body == content


def test_extract_wikilinks_basic_target():
    links = extract_wikilinks("See [[Hello World]] for more.")
    assert len(links) == 1
    assert links[0].target == "Hello World"
    assert links[0].heading is None
    assert links[0].display is None
    assert links[0].is_embed is False


def test_extract_wikilinks_with_heading_and_display():
    links = extract_wikilinks("[[Page#Section|shown text]]")
    assert links[0].target == "Page"
    assert links[0].heading == "Section"
    assert links[0].display == "shown text"


def test_extract_wikilinks_embed_flag():
    links = extract_wikilinks("![[image.png]]")
    assert len(links) == 1
    assert links[0].target == "image.png"
    assert links[0].is_embed is True


def test_extract_wikilinks_with_trailing_empty_display_still_matches():
    # Regression test for a confirmed minor round-18 audit finding: same
    # bug/fix as render.py's _WIKILINK_PATTERN (see test_render.py's
    # sibling tests) -- the display group's character class required "+",
    # so "[[Page|]]" (a real, plausible trailing-empty-alias input, not a
    # contrived one) failed this regex entirely instead of matching with
    # an empty display. Before this fix, extract_wikilinks() -- and
    # therefore get_backlinks()/get_link_graph(), which are built on it --
    # silently missed this link altogether.
    links = extract_wikilinks("See [[Roadmap|]] for details.")
    assert len(links) == 1
    assert links[0].target == "Roadmap"
    assert links[0].display is None  # empty capture normalizes to None, same as "not provided"


def test_extract_wikilinks_with_trailing_empty_heading_still_matches():
    links = extract_wikilinks("Check [[Budget#]] section.")
    assert len(links) == 1
    assert links[0].target == "Budget"
    assert links[0].heading is None


def test_extract_wikilinks_does_not_catastrophically_backtrack_on_unterminated_brackets():
    # Regression test for a confirmed CRITICAL round-13 audit finding: the
    # identical character-class shape as render.py's _WIKILINK_PATTERN
    # (see that module's test for the full ReDoS explanation) is
    # independently duplicated here in _WIKILINK_RE -- verified
    # separately, this alone took ~4.4s for "[["*8000 before this fix.
    # Reachable from LocalFileStorage.get_backlinks()/get_link_graph(),
    # both of which re-scan every page's raw content on every single
    # request (this project's "compute-on-the-fly" design), so this
    # wasn't just a slow function -- it hung every page view and the
    # site-wide graph views for as long as one such page existed anywhere.
    start = time.process_time()
    extract_wikilinks("[[" * 8000 + "x")
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like the ReDoS regressed"


def test_extract_tags_does_not_quadratically_blow_up_on_unterminated_comment_markers():
    # Regression test for a performance bug introduced AND caught/fixed
    # within round 28 itself, while fixing that round's own confirmed
    # audit finding (_strip_comments()'s boundary-unaware stripping, see
    # test_extract_tags_stops_at_a_mid_tag_comment_matching_the_real_renderer
    # below): the first version of the boundary-aware fix
    # (_scan_real_content()) called _WIKILINK_RE.search(text, pos) AND
    # _COMMENT_RE.search(text, pos) independently on every loop iteration.
    # For content containing many comment-openers but no "[" anywhere at
    # all, the wikilink search had to re-scan the ENTIRE remaining text
    # from scratch, from scratch, on every single iteration, before
    # concluding it never matches -- classic O(n^2), the exact same class
    # of blowup round 13's own fix (see the test above) was built to
    # prevent, just via a different mechanism (repeated re-scanning
    # instead of catastrophic regex backtracking). Measured directly
    # before the fix: "%%" * 8000 (16KB) took ~0.72s; this app's own
    # content cap is ~20MB (schemas.py), so the true blowup would have
    # been effectively unbounded. Fixed by combining both patterns into
    # ONE alternation scanned via a single finditer() pass (_SCAN_RE).
    start = time.process_time()
    extract_tags("%%" * 8000 + "x")
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like the O(n^2) blowup regressed"


def test_extract_tags():
    assert extract_tags("#project and #project/sub, but not a C# language") == {"project", "project/sub"}


def test_extract_tags_allows_non_ascii_first_character():
    # _TAG_RE's first-char class used to be [A-Za-z], which silently
    # dropped any tag starting with a non-ASCII letter -- a real gap for a
    # wiki whose actual content is Korean (found auditing this).
    assert extract_tags("#버그 #진행중 #a한글") == {"버그", "진행중", "a한글"}


def test_extract_tags_still_rejects_bare_numbers():
    # A tag can't be pure digits -- [^\W\d_] (the fixed first-char class)
    # excludes digits same as the old [A-Za-z] did, just not *other*
    # languages' letters too.
    assert extract_tags("#123 #4a") == set()


def test_extract_tags_ignores_atx_heading_hash_at_line_start():
    # "#" immediately followed by a space (as in ATX headings) never forms
    # a valid tag under the tag regex's [A-Za-z] first-char requirement.
    assert extract_tags("# Heading\nSome #realtag here") == {"realtag"}


def test_extract_tags_merges_frontmatter_tags_list():
    content = "---\ntags: [alpha, beta]\n---\n#inline body\n"
    assert extract_tags(content) == {"alpha", "beta", "inline"}


def test_extract_tags_frontmatter_scalar_and_comma_separated():
    content = "---\ntags: gamma, delta\n---\nbody\n"
    assert extract_tags(content) == {"gamma", "delta"}


def test_extract_tags_frontmatter_strips_leading_hash_and_drops_blanks():
    content = "---\ntags: ['#epsilon', '']\n---\nbody\n"
    assert extract_tags(content) == {"epsilon"}


def test_extract_tags_frontmatter_blank_list_item_is_not_a_none_tag():
    """Regression test for a round-11 audit finding: `tags:\\n  - a\\n  -\\n  - c`
    is valid YAML that parses to `['a', None, 'c']`, and the old code only
    guarded against list/dict-shaped entries, not None -- so `str(None)`
    survived as a literal phantom tag `"None"`."""
    content = "---\ntags:\n  - a\n  -\n  - c\n---\nbody\n"
    assert extract_tags(content) == {"a", "c"}


def test_extract_tags_no_frontmatter_tags_property_is_a_noop():
    content = "---\ntitle: no tags key here\n---\n#justinline\n"
    assert extract_tags(content) == {"justinline"}


def test_extract_tags_frontmatter_yaml_anchor_bomb_does_not_hang():
    """Regression test for a confirmed round-6 audit finding: a small
    (~500-byte) frontmatter block using YAML's anchor/alias syntax
    (`&name`/`*name`) can describe an exponentially large *shared-
    reference* structure -- yaml.safe_load() itself builds this cheaply as
    a DAG (no blowup there), but the old code called `str()` on whatever
    the `tags:` value was, and str() on a Python list/dict recursively
    re-stringifies every element with no dedup, fully materializing the
    exponential structure into one giant string. Verified directly before
    this fix: ~1s at 24 nesting levels, ~4x growth per +2 levels --
    extrapolating to tens of seconds/OOM well within a plausible payload
    size, and reachable by anyone who can save a page (this app has no
    real auth) then triggered by any unauthenticated GET /tags/{tag} or
    GET /graph(-page) (both call extract_tags() once per page in the whole
    wiki on every request). This test would hang/OOM before the fix; a
    tight timeout isn't needed since the fix makes it instant either way,
    but the point is it must return promptly with no crash."""
    lines = ['a0: &a0 ["x"]']
    for i in range(1, 30):
        lines.append(f"a{i}: &a{i} [*a{i - 1},*a{i - 1}]")
    lines.append("tags: *a29")
    content = "---\n" + "\n".join(lines) + "\n---\nbody\n"

    # A nested-list-shaped `tags:` value isn't a valid tag entry to begin
    # with, so the safe, correct behavior is "contributes no tags", not an
    # error -- same degrade-gracefully spirit as every other malformed-
    # frontmatter case split_frontmatter/extract_tags already handles.
    assert extract_tags(content) == set()


def test_resolve_target_path_exact_and_bare_name():
    index = build_target_index(["notes/hello.md", "world.md"])
    assert resolve_target_path("hello", index) == "notes/hello.md"
    assert resolve_target_path("world", index) == "world.md"
    assert resolve_target_path("world.md", index) == "world.md"


def test_resolve_target_path_missing_returns_none():
    assert resolve_target_path("nope", build_target_index(["world.md"])) is None


def test_resolve_target_path_ambiguous_picks_deterministic_match():
    index = build_target_index(["b/dup.md", "a/dup.md"])
    assert resolve_target_path("dup", index) == "a/dup.md"  # min() -> sorts first


def test_resolve_target_path_matches_across_unicode_normalization_forms():
    # Regression test for a confirmed round-7 audit finding: an NFD-
    # normalized page filename (as e.g. content copied from an NFD-
    # producing source, or a tool that doesn't normalize, would write) and
    # an NFC-typed wikilink target are the same string to a human ("café"
    # looks identical either way) but used to fail a plain `==` comparison
    # -- Python's `unicodedata.normalize('NFD', 'café.md')` is 8 code
    # points vs. the NFC form's 7. Distinct from the separately-deferred
    # GPC-191 case-insensitive-filesystem-aliasing question (that's about
    # case folding; this reproduces on case-sensitive filesystems too,
    # between two strings of identical case).
    import unicodedata

    nfd_name = unicodedata.normalize("NFD", "café.md")
    nfc_target = unicodedata.normalize("NFC", "café")
    assert len(nfd_name) != len(unicodedata.normalize("NFC", "café.md"))  # sanity: genuinely different code points
    assert resolve_target_path(nfc_target, build_target_index([nfd_name])) == nfd_name  # original, un-normalized path


def test_resolve_target_path_md_suffix_check_is_case_insensitive():
    # Regression test for a confirmed round-7 audit finding: a wikilink
    # target that already includes the extension but in different case
    # (e.g. "Page.MD") used to get ".md" appended again ("Page.MD.md"),
    # since the suffix check was `target.endswith(".md")` (case-sensitive).
    # This doesn't make "Page.MD" resolve against a real "Page.md" (that's
    # the same separately-deferred case-folding question as the Unicode
    # test above) -- it only stops the double-suffix from ever being
    # produced in the first place, which is the narrower, real bug.
    assert resolve_target_path("Page.MD", build_target_index(["Page.MD"])) == "Page.MD"


def test_build_target_index_is_reusable_across_many_resolve_calls():
    # Regression test for a confirmed major round-16 audit finding:
    # resolve_target_path() used to take the raw known_paths list and
    # re-derive its NFC-normalized lookup structure from scratch on EVERY
    # call -- and it's called once per wikilink, from render.py (once per
    # page render) and storage/local.py's get_backlinks()/get_link_graph()
    # (once per link of every OTHER page scanned) -- turning an accepted
    # O(P) per-request cost into O(P^2 x L). build_target_index() is built
    # ONCE per outer call and reused across every resolve_target_path()
    # call that follows -- this just pins that the SAME index correctly
    # resolves multiple different targets, not a performance assertion
    # (see the storage-layer tests for a direct timing regression guard).
    index = build_target_index(["a.md", "notes/b.md", "c.md"])
    assert resolve_target_path("a", index) == "a.md"
    assert resolve_target_path("b", index) == "notes/b.md"
    assert resolve_target_path("c", index) == "c.md"
    assert resolve_target_path("nope", index) is None


def test_unique_id_first_use_is_unchanged():
    used = set()
    assert unique_id("foo", used) == "foo"
    assert used == {"foo"}


def test_unique_id_suffixes_on_repeat():
    used = {"foo"}
    assert unique_id("foo", used) == "foo_1"
    assert used == {"foo", "foo_1"}


def test_unique_id_does_not_produce_a_literal_duplicate_across_bases():
    # The bug this function replaced a naive "count per base" scheme to
    # fix: an explicit literal id ("foo_1") must not collide with a
    # different base's auto-generated suffix.
    used = set()
    assert unique_id("foo", used) == "foo"
    assert unique_id("foo", used) == "foo_1"  # auto-suffixed
    assert unique_id("foo_1", used) == "foo_1_1"  # literal "foo_1" already taken -> bumped again
    assert used == {"foo", "foo_1", "foo_1_1"}


# -- regression tests for round-20 audit findings -------------------------


def test_extract_tags_captures_trailing_combining_marks():
    # Regression test for a confirmed major round-20 audit finding: `\w`
    # (used for every tag character after the first) does not match a
    # Unicode combining mark (category Mn/Mc/Me, e.g. U+0301 COMBINING
    # ACUTE ACCENT) -- only the base letter it attaches to. An NFD-
    # decomposed accented tag used to have its match stop right after the
    # base letter, silently dropping the diacritic from the captured tag
    # text.
    nfd = unicodedata.normalize("NFD", "café")
    assert nfd != "café"  # sanity: genuinely a different code-point sequence
    assert extract_tags(f"#{nfd} text") == {"café"}


def test_extract_tags_nfc_normalizes_both_inline_and_frontmatter_tags():
    # Regression test for a confirmed minor round-20 audit finding:
    # extract_tags() (and its frontmatter branch) compared/stored tag
    # strings with no Unicode normalization at all -- two pages using the
    # same tag typed in different Unicode compositions (both display
    # identically) produced two distinct, unequal Python strings.
    nfc = unicodedata.normalize("NFC", "버그")
    nfd = unicodedata.normalize("NFD", "버그")
    assert nfc != nfd  # sanity

    assert extract_tags(f"#{nfc} inline") == extract_tags(f"#{nfd} inline")
    assert extract_tags(f"---\ntags: [{nfc}]\n---\nbody") == extract_tags(f"---\ntags: [{nfd}]\n---\nbody")
    # Cross-form too: an inline tag in one composition must equal a
    # frontmatter tag in the OTHER.
    assert extract_tags(f"#{nfc} inline") == extract_tags(f"---\ntags: [{nfd}]\n---\nbody")


def test_extract_wikilinks_backslash_escaped_bang_is_not_an_embed():
    # Regression test for a confirmed major round-20 audit finding:
    # `\![[Target]]` is an author explicitly escaping the `!` to get a
    # normal link, not an embed -- but this raw-text extractor (with no
    # awareness of mistune's own escape processing) used to report
    # is_embed=True regardless, disagreeing with what the page actually
    # renders as (see test_render.py's matching render-side fix).
    links = extract_wikilinks(r"See \![[Target]] for an example.")
    assert len(links) == 1
    assert links[0].target == "Target"
    assert links[0].is_embed is False


def test_extract_wikilinks_unescaped_bang_is_still_an_embed():
    # Regression guard for the fix above: a real, unescaped `!` before
    # `[[...]]` must still be reported as an embed.
    links = extract_wikilinks("See ![[Target]] for an example.")
    assert len(links) == 1
    assert links[0].is_embed is True


def test_extract_wikilinks_backslash_parity_before_bang():
    # Regression test for a confirmed minor round-23 audit finding: the
    # round-20 fix only checked whether the SINGLE character immediately
    # before "!" was a backslash -- correct for 0 or exactly 1 preceding
    # backslash, but wrong for an EVEN count (>=2): mistune's real escape
    # processing pairs backslashes two at a time, so an even count leaves
    # "!" completely unescaped (a REAL, rendered embed -- verified via
    # render_page_html), while the old check saw *a* backslash directly
    # before "!" and always concluded is_embed=False regardless of parity.
    for backslash_count, expected_is_embed in [(0, True), (1, False), (2, True), (3, False), (4, True)]:
        src = "See " + ("\\" * backslash_count) + "![[Target]] for an example."
        links = extract_wikilinks(src)
        assert len(links) == 1, f"{backslash_count} backslashes: expected exactly one link"
        assert links[0].is_embed is expected_is_embed, f"{backslash_count} backslashes"


def test_extract_tags_captures_combining_mark_in_the_middle_of_a_tag():
    # Regression test for a confirmed major round-23 audit finding:
    # extend_past_combining_marks() (the round-20 fix) only extended a
    # match past a combining mark immediately followed by the string's
    # true end -- every existing test only exercised that end-of-string
    # case. A combining mark followed by MORE tag characters (e.g. a
    # digit) made the base \w-regex stop at the mark, and the old
    # extend_past_combining_marks() never resumed matching what came
    # after it -- silently truncating the tag and leaking the remainder
    # as literal, unlinked text. Fixed by baking the combining-mark range
    # directly into _TAG_RE's own character class (matching how
    # callout.py's CALLOUT_MARKER already correctly handles this),
    # instead of trying to extend past the base regex's own match after
    # the fact.
    nfd = unicodedata.normalize("NFD", "résumé2024")
    nfc = unicodedata.normalize("NFC", "résumé2024")
    assert nfd != nfc  # sanity

    assert extract_tags(f"#{nfd} is a real tag") == {nfc}


def test_resolve_target_path_preserves_leading_unicode_whitespace():
    # Regression test for a confirmed minor round-24 audit finding:
    # resolve_target_path() re-stripped `target` with a bare `.strip()`,
    # which (unlike render.py's own ASCII-only `_STRIP_CHARS`, introduced
    # in round 12 for this exact reason) also strips Unicode category-Zs
    # whitespace (NBSP U+00A0, IDEOGRAPHIC SPACE U+3000, etc.) -- silently
    # discarding a leading/trailing non-ASCII-whitespace character from a
    # wikilink target right before the lookup that actually matters, even
    # though render.py's own token-parsing step deliberately preserves it.
    nbsp = "\xa0"
    idx = build_target_index([nbsp + "Target.md"])
    assert resolve_target_path(nbsp + "Target", idx) == nbsp + "Target.md"


def test_resolve_target_path_does_not_silently_resolve_to_the_wrong_page():
    # Regression guard for the fix above: when BOTH the NBSP-prefixed page
    # and a same-named page without the NBSP exist, a target with the
    # NBSP must resolve to the NBSP-prefixed one, not silently fall
    # through to the other (visually different, but string-different)
    # page.
    nbsp = "\xa0"
    idx = build_target_index([nbsp + "Target.md", "Target.md"])
    assert resolve_target_path(nbsp + "Target", idx) == nbsp + "Target.md"
    assert resolve_target_path("Target", idx) == "Target.md"


def test_extract_wikilinks_preserves_leading_unicode_whitespace_in_target():
    # Regression guard for the same round-24 finding: extract_wikilinks()
    # (used by get_backlinks()/get_link_graph()/the JSON API's `links`
    # field) never even got the ASCII-only-strip treatment to begin with
    # -- its own `target`/`heading`/`display` extraction was a bare
    # `.strip()` from the start.
    nbsp = "\xa0"
    links = extract_wikilinks(f"[[{nbsp}Target]]")
    assert len(links) == 1
    assert links[0].target == nbsp + "Target"


# -- regression tests for round-26 audit findings -------------------------


def test_extract_tags_captures_a_mid_word_combining_mark_from_a_non_latin_script():
    # Regression test for a confirmed major round-26 audit finding: round
    # 23's fix (see test_extract_tags_captures_combining_mark_in_the_middle_of_a_tag
    # above) baked ONLY the narrow ̀-ͯ range (Latin/Greek/
    # Cyrillic combining diacritics) into _TAG_RE's character class -- the
    # same incompleteness round 25 already found and fixed for callout.py's
    # marker regex. Scripts whose combining marks are interspersed
    # throughout a word rather than appearing as a single trailing run
    # (Hebrew nikud, Arabic tashkeel, Thai vowel/tone marks, Devanagari
    # matras) still made _TAG_RE stop at the first mid-word mark it didn't
    # recognize, silently truncating the tag with the remainder leaking as
    # unlinked plain text. Fixed by baking the FULL
    # markup.COMBINING_MARK_CHAR_CLASS_RANGES (every Unicode Mn/Mc/Me
    # codepoint) into _TAG_RE directly, matching callout.py's round-25 fix.
    hebrew = "שָׁלוֹם"  # Shin, Qamats (Mn), Shin-dot (Mn), Vav, Holam (Mn), Mem -- marks interspersed throughout
    assert extract_tags(f"#{hebrew} test") == {hebrew}


def test_extract_wikilinks_ignores_wikilink_shaped_text_in_frontmatter():
    # Regression test for a confirmed major round-26 audit finding:
    # extract_wikilinks() (unlike its sibling extract_tags(), which
    # explicitly calls split_frontmatter() first) scans the FULL raw page
    # content, frontmatter included -- a frontmatter property value
    # containing literal `[[Target]]`-shaped text (a real, common Obsidian-
    # vault authoring pattern, e.g. a `related:`/`source:` property) was
    # counted as a genuine wikilink even though nothing on the actually-
    # rendered page (which every rendering call site splits frontmatter off
    # of first) ever links to it -- producing phantom backlinks/graph
    # edges/PageRead.links entries with no corresponding visible link
    # anywhere.
    content = '---\nrelated: "[[target]]"\n---\nThis body has no real wikilink at all.\n'
    assert extract_wikilinks(content) == []


def test_extract_wikilinks_still_finds_real_links_in_the_body_alongside_frontmatter():
    # Regression guard for the fix above: a genuine [[wikilink]] in the
    # BODY must still be found even when frontmatter (with no wikilink-
    # shaped text of its own) precedes it -- the frontmatter-matters case,
    # not "extract_wikilinks() stopped finding real links at all".
    content = "---\ntitle: Hello\n---\nSee [[real target]] for more.\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "real target"


# -- regression tests for round-27 audit findings -------------------------


def test_extract_wikilinks_ignores_a_wikilink_hidden_inside_a_comment():
    # Regression test for a confirmed major round-27 audit finding: the
    # exact same bug class as the round-26 frontmatter fix above, one
    # level down -- render.py's wikicomment inline plugin renders a
    # %%...%% span as NOTHING (docs/SPEC.md Section 5.3.2), so a
    # [[Target]] an author deliberately hid inside a comment (an ordinary
    # way to leave a draft/internal cross-reference in the source without
    # it appearing on the rendered page) was still counted as a real link
    # by extract_wikilinks(), which never stripped %%...%% spans before
    # scanning for [[...]].
    content = "Some text. %%[[SecretPage]]%% more text.\n"
    assert extract_wikilinks(content) == []


def test_extract_wikilinks_finds_a_real_link_alongside_an_unrelated_comment():
    # Regression guard for the fix above: a genuine [[wikilink]] OUTSIDE a
    # comment must still be found, even when an unrelated %%comment%% is
    # also present elsewhere in the same content.
    content = "See [[real target]]. %%an unrelated aside, nothing wikilink-shaped here%%\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "real target"


def test_extract_tags_ignores_a_tag_hidden_inside_a_comment():
    # Regression test for a confirmed major round-27 audit finding: the
    # inline-#tag half of the identical %%comment%% leak -- see
    # test_extract_wikilinks_ignores_a_wikilink_hidden_inside_a_comment
    # above for the full reasoning.
    content = "Some text. %% #secrettag %% more text.\n"
    assert extract_tags(content) == set()


def test_extract_tags_finds_a_real_tag_alongside_an_unrelated_comment():
    # Regression guard for the fix above: a genuine inline #tag OUTSIDE a
    # comment must still be found.
    content = "#realtag some text. %%an unrelated aside%%\n"
    assert extract_tags(content) == {"realtag"}


def test_extract_tags_frontmatter_tags_property_is_unaffected_by_comment_stripping():
    # Regression guard: comment-stripping only applies to the INLINE #tag
    # scan -- frontmatter's own `tags:` property (plain YAML, no %%...%%
    # comment syntax of its own) must be completely unaffected.
    content = "---\ntags: [fromfrontmatter]\n---\n%%just a comment, no tags here%%\n"
    assert extract_tags(content) == {"fromfrontmatter"}


# -- regression tests for round-28 audit findings -------------------------


def test_extract_tags_stops_at_a_mid_tag_comment_matching_the_real_renderer():
    # Regression test for a confirmed major round-28 audit finding: round
    # 27's _strip_comments() blindly stripped %%...%% GLOBALLY before
    # scanning for #tags -- so "#ta%%c%%g" became "#tag" BEFORE the tag
    # regex ever ran, extracting the merged tag "tag". But the real
    # renderer never does this: mistune's tag rule's own character class
    # doesn't include '%', so its match simply stops at "ta" (the first
    # '%'), the comment rule then separately consumes "%%c%%" (rendering
    # nothing), and "g" is left over as plain, unlinked text -- the real
    # page has a #ta tag, never a #tag one. GET /tags/tag would list this
    # page under a tag invisible on the rendered page; GET /tags/ta
    # (the tag that IS visibly rendered) would NOT find it.
    from moziwiki.render import render_page_html

    content = "#ta%%c%%g"
    assert extract_tags(content) == {"ta"}
    # Sanity: confirm the real renderer agrees with this, not the other way.
    html = render_page_html(content, [])
    assert '<a class="wikitag" href="/tags/ta">#ta</a>g' in html


def test_extract_wikilinks_treats_a_percent_sign_inside_a_target_as_literal_text():
    # Regression test for a confirmed major round-28 audit finding: round
    # 27's blind global strip turned "[[Ta%%c%%rget]]" into "[[Target]]"
    # BEFORE the wikilink regex ever ran, resolving a link to "Target.md"
    # that the actual rendered page never creates. mistune's wikilink
    # target character class already tolerates '%' (it excludes only
    # ']'/'|'/'#'/'['), so the wikilink rule's own trigger ('[') occurs
    # BEFORE the embedded comment's own trigger ('%') and wins that whole
    # span -- the real render is an UNRESOLVED link to the literal page
    # "Ta%%c%%rget", never a resolved link to "Target".
    from moziwiki.render import render_page_html

    content = "[[Ta%%c%%rget]]"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Ta%%c%%rget"

    html = render_page_html(content, ["Target.md"])
    assert "wikilink-new" in html  # unresolved -- never matches Target.md
    assert "Ta%%c%%rget" in html
    assert "/wiki/Target" not in html


def test_extract_wikilinks_still_ignores_a_comment_that_fully_precedes_a_wikilink():
    # Regression guard for the fix above: the round-26/27 motivating case
    # (a comment's OWN trigger occurring before an unrelated wikilink's)
    # must still work -- "%%[[SecretPage]]%%" is a real comment that
    # fully consumes the wikilink inside it, exactly as before.
    content = "%%[[SecretPage]]%% no real link here"
    assert extract_wikilinks(content) == []


def test_extract_tags_lookbehind_still_correct_right_after_a_wikilink_with_no_space():
    # Regression guard for the fix above: _TAG_RE's own `(?<!\S)` lookbehind
    # (a tag must not be glued directly onto other content) must see the
    # REAL preceding character across a text-run boundary too -- a '#'
    # immediately following "]]" with no separating whitespace is NOT a
    # tag in the real renderer (the character right before '#' is ']', not
    # whitespace), and this must stay true even though "]]" ends a
    # wikilink match (a different _scan_real_content() item) rather than
    # plain text.
    content = "[[Page]]#nottag"
    assert extract_tags(content) == set()


# -- regression tests for round-29 audit findings -------------------------


def test_extract_wikilinks_ignores_a_phantom_link_escaped_by_a_leading_backslash():
    # Regression test for a confirmed minor round-29 audit finding: an ODD
    # number of backslashes immediately before a plain (non-embed) "[["
    # escapes it in real mistune rendering (its built-in escape rule
    # consumes "\[", leaving a single unpaired "[" the wikilink rule can
    # never match against) -- the whole thing renders as literal
    # "[[Target]]" text, not a link. extract_wikilinks() had no awareness
    # of this at all (only the embed "!" marker had backslash-parity
    # handling, round 23) and unconditionally reported a phantom link.
    from moziwiki.render import render_page_html

    content = "\\[[Target]]"
    assert extract_wikilinks(content) == []
    # Sanity: confirm the real renderer agrees -- no <a> tag anywhere.
    html = render_page_html(content, ["Target.md"])
    assert "<a" not in html
    assert "[[Target]]" in html


def test_extract_wikilinks_even_backslash_count_before_bracket_is_still_a_real_link():
    # Regression guard for the fix above: an EVEN backslash count pairs up
    # completely (each "\\" pair renders as one literal backslash), leaving
    # the "[[" itself fully unescaped -- a real, live link, exactly the
    # same parity rule already established for the embed "!" marker.
    from moziwiki.render import render_page_html

    content = "\\\\[[Target]]"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Target"

    html = render_page_html(content, ["Target.md"])
    assert '<a class="wikilink" href="/wiki/Target">Target</a>' in html


def test_extract_wikilinks_finds_a_live_link_hidden_by_an_escaped_comment_opener():
    # Regression test for a confirmed minor round-29 audit finding: an ODD
    # backslash count immediately before what would otherwise be a
    # comment's opening "%%" escapes just the FIRST "%" -- so the "%%"
    # pair never actually forms, no comment opens at all, and a wikilink
    # sitting right after it is a REAL, live link in the real renderer.
    # extract_wikilinks() used to swallow the whole "%%...%%"-shaped span
    # unconditionally as a comment, silently missing a real, rendered link.
    from moziwiki.render import render_page_html

    content = "\\%%[[Target]]%%"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Target"

    html = render_page_html(content, ["Target.md"])
    assert '<a class="wikilink" href="/wiki/Target">Target</a>' in html


def test_extract_wikilinks_even_backslash_count_before_percent_is_a_real_comment():
    # Regression guard for the fix above: an EVEN backslash count before
    # the comment's own "%%" leaves it fully unescaped -- a real comment
    # that swallows the wikilink inside it, exactly as round 26-28 already
    # established for the un-escaped case.
    content = "\\\\%%[[Target]]%%"
    assert extract_wikilinks(content) == []


def test_extract_tags_does_not_recurse_pathologically_on_many_nested_escaped_comment_opens():
    # Regression test for a performance/stability concern raised while
    # fixing the finding above: the escaped-comment-opener fix recurses
    # into the interior of an escaped "%%...%%"-shaped span to find real
    # content inside it -- verifies this stays fast and doesn't blow
    # Python's recursion limit even for a deeply-nested adversarial input
    # (each level finds exactly one new escaped comment-open strictly
    # inside the previous one's own match span).
    #
    # This input no longer reaches that recursion at all, and the comment
    # above claimed it did until round 47 corrected it: since round 45,
    # `_mask_code()` blanks every escape PAIR before `_scan_range()` runs,
    # so none of these "\%%" opens survives to be demoted or recursed
    # into. The guard is kept because the same adversarial shape still has
    # to stay linear through the masking pass it now goes through instead,
    # and the OUTCOME is pinned below rather than only the time budget.
    # `test_the_escaped_trigger_branches_in_the_scanner_still_run` (at the
    # end of this file) is what exercises the recursion itself.
    n = 2000
    content = ("\\%%" * n) + "x" + ("%%" * n)
    start = time.process_time()
    assert extract_tags(content) == set()  # must not raise RecursionError or hang
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for round-30 audit findings -------------------------


def test_extract_wikilinks_ignores_a_whitespace_only_target():
    # Regression test for a confirmed minor round-30 audit finding:
    # _WIKILINK_RE's target group uses "+" (one-or-more) specifically so a
    # genuinely empty "[[]]" never matches at all -- but a target
    # consisting of NOTHING BUT spaces (e.g. "[[   ]]") still satisfies
    # "+", and this function stripped it down to an empty string with no
    # guard, producing a phantom WikiLink(target='', ...) with no
    # corresponding visible link anywhere on the rendered page (see
    # render.py's matching _parse_wikilink fix -- "[[   ]]" now renders
    # as plain literal text, not a broken link, and this extractor must
    # agree).
    assert extract_wikilinks("See [[   ]] here.") == []


def test_extract_wikilinks_whitespace_only_target_with_display_is_still_ignored():
    # Regression guard for the fix above: a present display/heading does
    # not rescue a whitespace-only target.
    assert extract_wikilinks("See [[   |Display Text]] here.") == []


# -- regression tests for round-32 audit findings -------------------------


def test_extract_wikilinks_ignores_a_link_hidden_inside_inline_math():
    # Regression test for a confirmed medium round-32 audit finding:
    # mistune's inline math rule triggers on "$" and its math_text
    # character class ([^$\n]) tolerates "[", "]", and "#" -- so
    # "$[[Target]]$" is consumed WHOLE as opaque math by the real
    # renderer, and no <a> is ever emitted. extract_wikilinks() had zero
    # awareness of math syntax and still reported this as a real link.
    from moziwiki.render import render_page_html

    content = "$[[Target]]$"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, ["Target.md"])
    assert "<a" not in html
    assert 'class="math"' in html


def test_extract_tags_ignores_a_tag_hidden_inside_inline_math():
    # Regression test for the identical round-32 finding applied to tags.
    from moziwiki.render import render_page_html

    content = "See $x + #foo$ result"
    assert extract_tags(content) == set()
    html = render_page_html(content, [])
    assert "wikitag" not in html
    assert 'class="math"' in html


def test_extract_wikilinks_ignores_a_link_hidden_inside_block_math():
    # Regression guard for the fix above: the same swallowing happens for
    # a "$$...$$" block-math span, single-line or multi-line.
    assert extract_wikilinks("$$[[Target]]$$") == []
    assert extract_wikilinks("a $$\nf(x) = [[Target]]\n$$ b") == []


def test_extract_wikilinks_an_escaped_dollar_leaves_a_real_link_intact():
    # Regression guard for the fix above: a backslash-escaped leading "$"
    # never opens math at all in the real renderer (confirmed directly:
    # "\$[[Target]]$" renders literal "$", then a live <a>, then a
    # literal "$") -- extract_wikilinks() must find the real link here,
    # not swallow it as (non-existent) math, mirroring the exact
    # backslash-parity handling already established for comments.
    from moziwiki.render import render_page_html

    content = "\\$[[Target]]$"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Target"

    html = render_page_html(content, ["Target.md"])
    assert '<a class="wikilink" href="/wiki/Target">Target</a>' in html


def test_extract_wikilinks_and_tags_still_find_real_links_and_tags_alongside_math():
    # Regression guard: ordinary, non-math wikilinks/tags elsewhere in the
    # same content must be completely unaffected by the math-awareness fix.
    content = "normal $5$ and [[Real]] and #tag"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Real"
    assert extract_tags(content) == {"tag"}


def test_extract_tags_does_not_quadratically_blow_up_on_many_dollar_signs():
    # Performance regression guard for the fix above, mirroring the
    # existing comment-marker pin just above: adversarial content with
    # many "$" openers but no real math close must still scan in O(n),
    # not re-trigger the two-independent-searches O(n^2) class of bug
    # this module's own _SCAN_RE comment already documents at length.
    content = "$" * 8000 + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for round-33 audit findings -------------------------


def test_extract_wikilinks_does_not_span_a_wikilink_across_a_blank_line():
    # Regression test for a confirmed HIGH round-33 audit finding:
    # _scan_range() had no model of mistune's block structure -- a blank
    # line always terminates any in-progress inline span in the real
    # renderer (inline parsing runs once per block), but the raw regex
    # scanner happily matched "[[" and "]]" straddling one. Before this
    # fix, extract_wikilinks("[[\n\nTarget]]\n") reported a phantom link
    # even though the real render is two separate, non-linked paragraphs.
    from moziwiki.render import render_page_html

    content = "[[\n\nTarget]]\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, ["Target.md"])
    assert "<a" not in html


def test_extract_wikilinks_does_not_span_a_wikilink_across_a_heading_or_list():
    # Regression test for the realistic variant of the finding above: an
    # unclosed "[[" followed, several unrelated blocks later, by
    # coincidental "]]" text must not become a phantom link with garbage
    # heading/list content stitched into its heading field.
    content = "See [[ this note for details\n\n## Unrelated heading\n\n- some list item\n- another one]] more text\n"
    assert extract_wikilinks(content) == []


def test_extract_wikilinks_a_heading_interrupts_a_paragraph_with_no_blank_line():
    # Regression guard for the fix above: CommonMark lets an ATX heading
    # interrupt an in-progress paragraph with NO blank line required --
    # this must terminate an open "[[" span just as reliably as a blank
    # line does.
    from moziwiki.render import render_page_html

    content = "[[Target\n# Heading\nMore]]\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, ["Target.md"])
    assert "<a" not in html


def test_extract_tags_finds_a_tag_hidden_by_a_comment_that_never_completes_within_one_block():
    # Regression test for the FALSE NEGATIVE (more dangerous) direction
    # of the same round-33 finding: neither paragraph individually
    # contains a complete "%%...%%" pair (the blank line between them
    # ends the first paragraph's block before the comment ever closes),
    # so the comment plugin never actually fires in the real renderer --
    # "#tag_inside_p1" is a live, clickable tag. extract_tags() used to
    # wrongly treat the whole span as one comment (falsely believing it
    # spanned the blank line) and silently drop the tag.
    from moziwiki.render import render_page_html

    content = "%%open #tag_inside_p1\n\nclose%%\n"
    assert extract_tags(content) == {"tag_inside_p1"}
    html = render_page_html(content, [])
    assert 'class="wikitag"' in html
    assert "tag_inside_p1" in html


def test_extract_tags_finds_a_tag_hidden_by_multiline_math_that_never_completes():
    # Regression guard for the fix above: the identical false-negative
    # reproduces for both multi-line math forms (backtick-quoted and
    # "$$...$$"), not just "%%...%%" comments.
    assert extract_tags("$`open #tag_inside_p1\n\nclose`$\n") == {"tag_inside_p1"}
    assert extract_tags("$$open #tag_inside_p1\n\nclose$$\n") == {"tag_inside_p1"}


def test_extract_wikilinks_and_tags_still_work_normally_within_a_single_block():
    # Regression guard: ordinary, real multi-line constructs that
    # legitimately stay within ONE block (a wikilink or comment spanning
    # an ordinary line break with no blank line/heading/list between)
    # must be completely unaffected by the chunk-splitting fix.
    links = extract_wikilinks("[[Multi\nLine\nTarget]]\n")
    assert len(links) == 1
    assert links[0].target == "Multi\nLine\nTarget"
    assert extract_tags("%%hidden #tag\nstill hidden%% visible #real\n") == {"real"}


def test_extract_tags_does_not_quadratically_blow_up_on_many_short_paragraphs():
    # Performance regression guard for the block-splitting fix: many
    # short blocks (a realistic large wiki page, not adversarial) must
    # still scan in roughly linear time -- the chunk-splitting itself is
    # a single O(n) pass over the text.
    content = ("para\n\n" * 50_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for round-34 audit findings -------------------------


def test_extract_tags_a_comment_spanning_two_blockquote_continuation_lines_is_still_hidden():
    # Regression test for a confirmed HIGH round-34 audit finding: round
    # 33's own block-boundary-aware chunking force-closed the chunk on
    # EVERY line matching its combined list/blockquote pattern -- correct
    # for list items (each marker really is a new block), but wrong for
    # blockquotes: a repeated ">" on consecutive lines of an ALREADY-OPEN
    # blockquote does NOT start a new block in CommonMark, it's the
    # normal way to continue the same paragraph (exactly how every
    # callout body -- callout.py's whole feature, since a callout IS a
    # blockquote -- is written). Before this fix, a "%%...%%" comment
    # spanning two ">" lines got torn into two separate chunks, so
    # neither half ever completed the pair -- the hidden tag inside it
    # leaked out as a phantom, even though the real renderer keeps it
    # genuinely hidden (the comment plugin DOES fire, since the
    # blockquote's own inline content is one continuous paragraph).
    from moziwiki.render import render_page_html

    content = "> intro %%hidden\n> #secret%% done\n"
    assert extract_tags(content) == set()
    html = render_page_html(content, [])
    assert "secret" not in html


def test_extract_wikilinks_finds_a_link_spanning_two_blockquote_continuation_lines():
    # Regression test for the mirror-image (false negative) direction of
    # the same round-34 finding: a real, rendered wikilink inside a
    # multi-line callout body used to silently vanish from
    # extract_wikilinks() (and therefore PageRead.links/backlinks/graph)
    # because its "[[...]]" span got torn apart by the over-eager
    # per-line re-chunking on every ">" line.
    from moziwiki.render import render_page_html

    content = "> [!note] Title\n> See also [[Related]] for more.\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Related"
    html = render_page_html(content, ["Related.md"])
    assert '<a class="wikilink" href="/wiki/Related">Related</a>' in html


def test_extract_tags_a_new_blockquote_after_a_blank_line_is_still_its_own_chunk():
    # Regression guard for the fix above: two SEPARATE blockquotes
    # (genuinely different blocks, split by a blank line) must still be
    # scanned independently -- the fix only stops RE-chunking on
    # CONSECUTIVE ">" lines, not on every ">" line unconditionally.
    assert extract_tags("> #tag1\n\n> #tag2\n") == {"tag1", "tag2"}


def test_extract_wikilinks_list_items_still_re_chunk_on_every_marker_line():
    # Regression guard: the fix is scoped to blockquotes only -- list
    # items must still re-chunk on EVERY marker line (each one really is
    # a new block/list item in CommonMark), unlike blockquotes.
    #
    # CONSECUTIVE markers with nothing else between them, first -- found
    # auditing this in round 47: the longer case below is the only thing
    # this test used to assert, and its blank line and ATX heading already
    # close the chunk on their own, so it passed with list re-chunking
    # entirely disabled. Applying the blockquote rule ("don't re-chunk when
    # the previous line was also a marker") to lists merges these two lines
    # and fabricates WikiLink(target="Pa\n- ge") -- a phantom /graph edge
    # the renderer never emits.
    assert extract_wikilinks("- [[Pa\n- ge]] link\n") == []
    content = "See [[ this note for details\n\n## Unrelated heading\n\n- some list item\n- another one]] more text\n"
    assert extract_wikilinks(content) == []


def test_extract_tags_does_not_quadratically_blow_up_on_many_blockquote_lines():
    # Performance regression guard for the fix above: many consecutive
    # blockquote-marker lines (a large, real callout/quote block, not
    # adversarial) must still scan in roughly linear time.
    content = ("> quote\n" * 50_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for round-35 audit findings -------------------------


def test_extract_wikilinks_a_nested_blockquote_interrupts_an_open_quote_paragraph():
    # Regression test for a confirmed HIGH round-35 audit finding: round
    # 34's "a repeated '>' line continues the same chunk" fix tested only
    # whether a line ITSELF started with '>', never what followed that
    # marker -- but a DEEPER nested blockquote ("> > ...") interrupts an
    # in-progress paragraph inside an already-open quote exactly like at
    # the top level (mistune's real block parser strips the outer '>'
    # from both lines, sees the second line's remainder itself starts
    # with '>', and opens a genuinely separate, deeper blockquote
    # paragraph). Before this fix, an unclosed "[[" on the first line
    # kept matching into the second, nested-quote line, producing a
    # phantom link with a garbage, quote-marker-polluted target even
    # though nothing renders as a link at all.
    from moziwiki.render import render_page_html

    content = "> Some [[Pa\n> > ge]] link\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, known_paths=["Pa\n> > ge.md"])
    assert "<a" not in html


def test_extract_wikilinks_a_list_item_interrupts_an_open_quote_paragraph():
    # Regression guard for the fix above: the identical interruption
    # happens for a list item opened right after a continuing '>' line,
    # not just a deeper nested blockquote.
    from moziwiki.render import render_page_html

    content = "> [[Pa\n> - ge]] link\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, known_paths=["Pa\n> - ge.md"])
    assert "<a" not in html


def test_extract_tags_a_list_item_inside_a_quote_does_not_swallow_a_real_tag():
    # Regression test for the MORE SEVERE, opposite-direction failure of
    # the same round-35 finding: a real, visibly rendered tag used to
    # silently vanish from extract_tags() because the wrongly-extended
    # phantom wikilink match (spanning across the list-item boundary)
    # swallowed the tag text into its own "heading" capture group
    # (_WIKILINK_RE's heading group happily starts at any '#'). Since
    # extract_tags() backs GET /tags/{tag}'s membership check and
    # get_link_graph()'s page_tags, this was a genuine, silent data-loss
    # bug in the tag index, not merely a cosmetic phantom-link nit.
    from moziwiki.render import render_page_html

    content = "> Some [[Real Page\n> - #tag]]\n"
    assert extract_tags(content) == {"tag"}
    assert extract_wikilinks(content) == []
    html = render_page_html(content, known_paths=[])
    assert 'class="wikitag"' in html
    assert "tag" in html


def test_extract_tags_a_heading_inside_a_quote_also_interrupts_the_paragraph():
    # Regression guard for the fix above: a heading marker right after a
    # continuing '>' line must interrupt too, not just list items/nested
    # blockquotes.
    content = "> [[Pa\n> # ge]] link\n"
    assert extract_wikilinks(content) == []


def test_extract_tags_ordinary_multi_line_blockquote_paragraphs_still_work():
    # Regression guard: the fix must not regress round 34's own core
    # case -- an ordinary paragraph (no nested block markers) spanning
    # multiple '>' lines of the same quote must still be scanned as one
    # continuous chunk.
    content = "> intro %%hidden\n> #secret%% done\n"
    assert extract_tags(content) == set()


def test_extract_tags_does_not_quadratically_blow_up_on_many_nested_blockquote_lines():
    # Performance regression guard for the fix above: many consecutive
    # NESTED blockquote-marker lines must still scan in roughly linear
    # time -- _blockquote_line_opens_a_nested_block() runs once per line,
    # not once per character.
    content = ("> > quote\n" * 50_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for round-36 audit findings -------------------------


def test_extract_wikilinks_a_bare_blockquote_line_ends_the_open_paragraph():
    # Regression test for a confirmed HIGH round-36 audit finding: round
    # 35's "does this line open a NESTED block" check only tested whether
    # the stripped content matched a heading/list/blockquote pattern -- an
    # EMPTY stripped content (a bare ">" line, nothing after the marker)
    # matches none of those, so it was still treated as an ordinary
    # paragraph-continuation line. But per CommonMark, a bare ">" line is
    # equivalent to a BLANK line inside the blockquote -- it terminates
    # the current paragraph, exactly like a genuine blank line does at
    # the top level. Before this fix, an unclosed "[[" on one line kept
    # matching across the bare ">" line into an unrelated one, producing
    # a phantom link with a garbage, quote-marker-and-newline-polluted
    # target even though the real renderer forms no link at all.
    from moziwiki.render import render_page_html

    content = "> [[Pa\n>\n> ge]] link\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, [])
    assert "<a" not in html


def test_extract_tags_a_bare_blockquote_line_does_not_hide_a_real_tag():
    # Regression test for the MORE SEVERE, opposite-direction failure of
    # the same round-36 finding: a real, visibly rendered tag used to
    # silently vanish from extract_tags() because the wrongly-merged
    # chunk (spanning across the bare ">" line) looked like one complete
    # "%%...%%" comment, even though the real renderer's paragraph break
    # at the bare ">" line means the comment plugin never actually fires
    # -- "#tag" is genuinely live and clickable on the page.
    from moziwiki.render import render_page_html

    content = "> %%hidden\n>\n> #tag%%\n"
    assert extract_tags(content) == {"tag"}
    html = render_page_html(content, [])
    assert 'class="wikitag"' in html


def test_extract_tags_a_bare_blockquote_line_inside_a_callout_body_also_works():
    # Regression guard for the fix above: the identical failure reproduces
    # inside a real callout body (callout.py's whole feature is built on
    # blockquote block-parsing), not just a plain blockquote.
    content = "> [!note] Title\n> %%hidden\n>\n> #tag%%\n"
    assert extract_tags(content) == {"tag"}


def test_extract_tags_blockquote_lines_with_only_trailing_whitespace_are_also_blank():
    # Regression guard: a ">" line followed by whitespace-only content
    # (e.g. a stray trailing space) must be treated the same as a bare
    # ">" line, not as real paragraph content.
    content = "> [[Pa\n> \n> ge]] link\n"
    assert extract_wikilinks(content) == []


def test_extract_tags_ordinary_multi_line_blockquote_paragraphs_still_unaffected_by_the_blank_check():
    # Regression guard: the fix must not regress round 34's own core
    # case -- an ordinary paragraph (no bare continuation lines) spanning
    # multiple real-content ">" lines must still be scanned as one chunk.
    content = "> intro %%hidden\n> #secret%% done\n"
    assert extract_tags(content) == set()


def test_extract_tags_does_not_quadratically_blow_up_on_many_bare_blockquote_lines():
    # Performance regression guard for the fix above: many consecutive
    # bare ">" lines must still scan in roughly linear time.
    content = ("> quote\n>\n" * 50_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for round-37 audit findings -------------------------


def test_extract_wikilinks_a_nested_heading_ends_the_chunk_at_the_line_boundary():
    # Regression test for a confirmed HIGH round-37 audit finding: an
    # ATX heading is ALWAYS exactly one line in CommonMark, regardless of
    # blockquote nesting depth -- round 35's fix already recognized a
    # nested heading as something that should START a fresh chunk, but
    # nothing forced the chunk to CLOSE again right after it, the way it
    # already does for a top-level heading. Before this fix, an unclosed
    # "[[" in the heading's own text kept matching straight into the
    # following, structurally unrelated paragraph, producing a phantom
    # link with a garbage target even though the real renderer forms no
    # link at all.
    from moziwiki.render import render_page_html

    content = "> # Heading [[Pa\n> ge]] link\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, [])
    assert "<a" not in html


def test_extract_tags_a_nested_heading_does_not_hide_a_real_tag_in_the_next_paragraph():
    # Regression test for the MORE SEVERE, opposite-direction failure of
    # the same round-37 finding: within the heading's own one-line block,
    # a "%%" trigger never finds a closing partner on that SAME line, so
    # it renders as inert literal text and "#tag" is a real, live,
    # clickable tag -- but the old merged-chunk behavior let the
    # following line's "%%" close the comment, silently swallowing the
    # real tag.
    from moziwiki.render import render_page_html

    content = "> # H %%hidden #tag more\n> stuff%% after\n"
    assert extract_tags(content) == {"tag"}
    html = render_page_html(content, [])
    assert 'class="wikitag"' in html


def test_extract_wikilinks_a_nested_heading_does_not_hide_a_real_link_in_the_next_paragraph():
    # Regression guard for the fix above: the identical dropped-content
    # failure reproduces for a real wikilink, not just a tag.
    from moziwiki.render import render_page_html

    content = "> # H %%\n> [[Real]] %%\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Real"
    html = render_page_html(content, ["Real.md"])
    assert '<a class="wikilink" href="/wiki/Real">Real</a>' in html


def test_extract_tags_a_heading_on_a_repeated_blockquote_line_still_interrupts_correctly():
    # Regression guard: round 35's own original test case (a heading on a
    # REPEATED ">" line, where the previous line was also blockquote
    # content) must still work correctly with the new close-after fix.
    content = "> [[Pa\n> # ge]] link\n"
    assert extract_wikilinks(content) == []


def test_extract_tags_does_not_quadratically_blow_up_on_many_nested_headings():
    # Performance regression guard for the fix above: many consecutive
    # nested-heading lines must still scan in roughly linear time.
    content = ("> # h\n> body\n" * 50_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


def test_extract_tags_ignores_a_tag_hidden_inside_a_callout_title():
    # Regression test for a confirmed MEDIUM round-37 audit finding:
    # callout.py's own module docstring documents, as a deliberate
    # "Known simplification", that a callout's title line is HTML-escaped
    # as plain text and never run through inline markdown at all
    # (render_callout() puts escape(title) directly into the output, no
    # mistune inline pass). But markup.py had zero awareness of the
    # callout marker syntax, scanning the marker+title line exactly like
    # an ordinary blockquote paragraph line -- a "#tag" written in a
    # callout's TITLE used to be extracted as a genuine, live tag even
    # though it's never rendered as one anywhere on the page.
    from moziwiki.render import render_page_html

    content = "> [!note] Title #tag\n> body\n"
    assert extract_tags(content) == set()
    html = render_page_html(content, [])
    assert "wikitag" not in html
    assert "Title #tag" in html


def test_extract_wikilinks_ignores_a_link_hidden_inside_a_callout_title():
    # Regression guard for the fix above: the identical false-positive
    # reproduces for a wikilink in a callout title, not just a tag.
    from moziwiki.render import render_page_html

    content = "> [!note] Title [[Real]]\n> body\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, ["Real.md"])
    assert "<a" not in html
    assert "Title [[Real]]" in html


def test_extract_tags_still_finds_a_real_tag_in_the_callout_body():
    # Regression guard for the fix above: the callout BODY (unlike the
    # title) genuinely IS run through mistune's normal inline rendering
    # -- a tag/link there must still be found normally.
    from moziwiki.render import render_page_html

    content = "> [!note] Title\n> body #realtag [[Real]]\n"
    assert extract_tags(content) == {"realtag"}
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Real"
    html = render_page_html(content, ["Real.md"])
    assert 'class="wikitag"' in html
    assert 'class="wikilink"' in html


def test_extract_tags_a_tag_shaped_callout_marker_text_on_a_continuation_line_is_not_special():
    # Regression guard: the SAME text shape ("[!type] Title") appearing
    # as a CONTINUATION line of an ALREADY-OPEN blockquote (not the
    # first line of a fresh one) is just ordinary paragraph text in the
    # real renderer, not a callout marker -- must be scanned normally,
    # not excluded.
    from moziwiki.render import render_page_html

    content = "> intro #tag\n> [!note] Title\n"
    assert extract_tags(content) == {"tag"}
    html = render_page_html(content, [])
    assert "callout" not in html


def test_extract_tags_does_not_quadratically_blow_up_on_many_callouts():
    # Performance regression guard for the fix above: many consecutive
    # callout blocks must still scan in roughly linear time.
    content = ("> [!note] Title\n> body\n\n" * 30_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for a confirmed MEDIUM round-38 audit finding: an
# ordered-list marker line ("5.", "0)", ...) used to unconditionally
# force-close the scanner's current chunk, but CommonMark only lets an
# ordered marker interrupt an ALREADY-OPEN paragraph when its start number
# is exactly 1 -- any other start value is swallowed as ordinary paragraph
# continuation text in the real renderer. A bullet marker ("-"/"*"/"+"),
# in contrast, always interrupts regardless of any number.


def test_extract_wikilinks_a_non_one_ordered_marker_does_not_tear_an_open_link():
    from moziwiki.render import render_page_html

    content = "Some para text [[Pa\n5. ge]] link\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Pa\n5. ge"
    html = render_page_html(content, [])
    assert "<a" in html
    assert "wikilink-new" in html


def test_extract_tags_a_non_one_ordered_marker_does_not_end_a_hidden_comment():
    from moziwiki.render import render_page_html

    content = "Some text %%hidden\n5. secret #tag%%\n"
    assert extract_tags(content) == set()
    html = render_page_html(content, [])
    assert "#tag" not in html
    assert "wikitag" not in html


def test_extract_wikilinks_a_paren_form_non_one_ordered_marker_also_does_not_tear():
    content = "Some para text [[Pa\n5) ge]] link\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Pa\n5) ge"


def test_extract_wikilinks_an_ordered_marker_starting_at_one_still_tears_correctly():
    # Regression guard: start=1 DOES interrupt a paragraph per CommonMark
    # -- must keep tearing the span the way it already correctly did
    # before this fix.
    from moziwiki.render import render_page_html

    content = "Some para text [[Pa\n1. ge]] link\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, [])
    assert "<a" not in html


def test_extract_wikilinks_a_bullet_marker_still_tears_regardless_of_any_number():
    # Regression guard: a bullet marker has no "start value" concept at
    # all and must keep unconditionally interrupting, exactly like before
    # this fix.
    content = "Some para text [[Pa\n- ge]] link\n"
    assert extract_wikilinks(content) == []


def test_extract_wikilinks_a_non_one_ordered_marker_as_the_very_first_line_still_starts_a_list():
    # When there's no open paragraph to interrupt in the first place (this
    # is the first line of the whole chunk, right after a blank line),
    # CommonMark lets an ordered list legitimately start at any number --
    # the marker line itself is still its own chunk, same as any other
    # list-item start, so a link fully contained within it is unaffected.
    content = "intro\n\n5. [[Real]] more\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Real"


def test_extract_wikilinks_a_non_one_ordered_marker_nested_in_a_blockquote_does_not_tear():
    # Companion to the top-level case above: the identical CommonMark
    # paragraph-interruption rule applies one level inside a blockquote
    # too (_blockquote_line_opens_a_nested_block's own use of the same
    # helper).
    from moziwiki.render import render_page_html

    content = "> Some para text [[Pa\n> 5. ge]] link\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    html = render_page_html(content, [])
    assert "<a" in html
    assert "wikilink-new" in html


def test_extract_wikilinks_does_not_quadratically_blow_up_on_many_non_one_ordered_markers():
    content = ("5. text\n" * 50_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for a confirmed MEDIUM round-39 audit finding: the
# round-37 callout-title exclusion above only ever recognized a callout
# marker+title line at the OUTERMOST level -- a callout nested one level
# inside an already-open blockquote/callout ("> > [!note] Title") wasn't
# recognized at all, so its title kept being scanned for phantom
# wikilinks/tags exactly like the round-37 finding, just one nesting
# level deeper.


def test_extract_tags_ignores_a_tag_hidden_inside_a_nested_callout_title():
    from moziwiki.render import render_page_html

    content = "> plain quote\n> > [!note] Title #tag\n> > body\n"
    assert extract_tags(content) == set()
    html = render_page_html(content, [])
    assert "wikitag" not in html
    assert "Title #tag" in html


def test_extract_wikilinks_ignores_a_link_hidden_inside_a_nested_callout_title():
    from moziwiki.render import render_page_html

    content = "> plain quote\n> > [!note] Title [[Real]]\n> > body\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, ["Real.md"])
    assert "<a" not in html
    assert "Title [[Real]]" in html


def test_extract_tags_still_finds_a_real_tag_in_a_nested_callouts_body():
    from moziwiki.render import render_page_html

    content = "> plain quote\n> > [!note] Title\n> > body #realtag [[Real]]\n"
    assert extract_tags(content) == {"realtag"}
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Real"
    html = render_page_html(content, ["Real.md"])
    assert 'class="wikitag"' in html
    assert 'class="wikilink"' in html


def test_extract_tags_a_callout_marker_shaped_text_on_a_same_depth_continuation_line_is_not_special():
    # Regression guard for the DEPTH-AWARE design of the round-39 fix:
    # both lines here are ALREADY 2 levels deep ("> >") from the very
    # first line -- the second line does NOT open a fresh, one-level-
    # deeper block, it merely CONTINUES the paragraph at the SAME depth
    # already established. mistune therefore treats "[!note] Title
    # #hashtag" as ordinary paragraph continuation text, not a callout at
    # all -- a real, live tag included. An earlier version of this fix
    # (using a single-level strip + a plain "was the previous line also a
    # blockquote line" flag, instead of TRUE nesting depth) couldn't tell
    # this apart from a genuinely fresh nested callout, and wrongly
    # excluded (hid) this real tag.
    from moziwiki.render import render_page_html

    content = "> > intro\n> > [!note] Title #hashtag\n"
    assert extract_tags(content) == {"hashtag"}
    html = render_page_html(content, [])
    assert "callout" not in html
    assert 'class="wikitag"' in html


def test_extract_tags_a_callout_marker_line_that_is_the_first_line_at_a_new_deeper_depth_is_a_real_callout():
    # Companion/contrast to the test above: here the SECOND line is what
    # introduces a new, deeper nesting level for the first time (line 1 is
    # only 1 level deep) -- mistune DOES treat this as a genuinely fresh
    # nested callout (verified directly against the real renderer), so the
    # scanner must exclude its title too, not just the "both lines already
    # equally deep" case above.
    from moziwiki.render import render_page_html

    content = "> intro #tag\n> > [!note] Title #hidden\n"
    assert extract_tags(content) == {"tag"}
    html = render_page_html(content, [])
    assert 'class="callout' in html
    assert "#hidden" in html  # literal, escaped title text -- not a live tag


def test_extract_tags_does_not_quadratically_blow_up_on_many_nested_callouts():
    content = ("> outer\n> > [!note] Title\n> > body\n\n" * 20_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for a confirmed MEDIUM round-39 audit finding:
# _split_into_scan_chunks() had zero awareness of multi-line "$$...$$"
# block math -- an interior line resembling a block boundary (blank line,
# ATX heading, list marker, blockquote marker) tore the math span into
# separate scan chunks, defeating _MATH_RE's own cross-newline matching
# and letting _WIKILINK_RE/_TAG_RE match inert LaTeX source text as if it
# were live wikilink/tag syntax.


def test_extract_wikilinks_a_heading_shaped_line_inside_block_math_is_still_inert():
    from moziwiki.render import render_page_html

    content = "$$\n# not a heading, just math [[HiddenMath]]\n$$\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, ["HiddenMath.md"])
    assert "<a" not in html


def test_extract_wikilinks_a_blank_line_and_list_marker_inside_block_math_are_still_inert():
    from moziwiki.render import render_page_html

    content = "$$\na\n\n[[HiddenMath2]]\n$$\n"
    assert extract_wikilinks(content) == []
    html = render_page_html(content, ["HiddenMath2.md"])
    assert "<a" not in html


def test_extract_tags_a_hashtag_shaped_line_inside_block_math_is_still_inert():
    from moziwiki.render import render_page_html

    content = "$$\n#nottag\n$$\n"
    assert extract_tags(content) == set()
    html = render_page_html(content, [])
    assert "wikitag" not in html


def test_extract_wikilinks_real_content_after_a_closed_math_block_still_scans():
    from moziwiki.render import render_page_html

    content = "$$\nx^2\n$$\n\n[[Real]] #realtag\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Real"
    assert extract_tags(content) == {"realtag"}
    html = render_page_html(content, ["Real.md"])
    assert 'class="wikilink"' in html
    assert 'class="wikitag"' in html


def test_split_into_scan_chunks_a_closing_dollar_dollar_with_leading_space_does_not_close_the_chunk():
    # Regression guard for the exact closing-delimiter shape mistune's
    # BLOCK math rule requires (verified directly against the real
    # renderer): a "$$" line with even one leading space does NOT close a
    # block math span at the BLOCK level -- mistune keeps consuming lines
    # until a true column-0 "$$" appears, so this scanner's chunk
    # boundary must not appear at the leading-spaced line either.
    #
    # Checked directly against _split_into_scan_chunks()'s own chunk
    # boundaries, not extract_wikilinks()'s end-to-end result: _MATH_RE
    # (this module's INLINE math pattern, reused here since there's no
    # separate BLOCK-math-aware regex) has its own, SEPARATE, pre-existing
    # non-greedy "match through the NEAREST $$" behavior that doesn't
    # itself understand the block rule's "closing $$ needs column 0"
    # nuance -- an independent, narrower gap this round-39 fix doesn't
    # touch (it's about chunk BOUNDARIES, not _MATH_RE's own matching
    # semantics; confirmed present identically even before this fix, and
    # even in code with no chunk-awareness at all). Asserting on the
    # chunk boundaries directly tests exactly what THIS fix is
    # responsible for, without depending on that separate, pre-existing
    # `_MATH_RE` characteristic.
    from moziwiki.markup import _split_into_scan_chunks

    content = "$$\na\n  $$\n[[StillHidden]]\n$$\nb\n"
    chunks = _split_into_scan_chunks(content)
    # Everything through the TRUE closing "$$" (and the trailing "b")
    # must be one contiguous run of chunks with no boundary carved out at
    # the leading-spaced "  $$" line specifically.
    covered = sorted(chunks)
    assert covered[0][0] == 0
    # No chunk boundary starts or ends exactly at the leading-spaced "$$"
    # line's own offsets -- i.e. that line was never treated as a genuine
    # block-boundary/close point.
    fake_close_start = content.index("  $$")
    fake_close_end = fake_close_start + len("  $$")
    boundary_offsets = {offset for start, end in chunks for offset in (start, end)}
    assert fake_close_start not in boundary_offsets
    assert fake_close_end not in boundary_offsets


def test_extract_wikilinks_a_single_line_dollar_dollar_span_is_unaffected():
    # Regression guard: the single-line $$...$$ form (already correctly
    # handled by _MATH_RE alone, no chunk-awareness needed) must keep
    # working exactly as before this fix.
    content = "text $$x [[NotALink]]$$ more [[RealLink]]"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "RealLink"


def test_an_unclosed_math_or_comment_delimiter_leaves_the_extractor_agreeing_with_the_renderer():
    """Was a "does not crash" test that asserted nothing about the ANSWER.

    Not crashing is the smaller half. The property that matters on this path
    is the one the masking exists for -- the extractor and the renderer agree
    about what is a link -- and an unclosed delimiter is exactly where a
    masker can run away and swallow the rest of the document. Each case takes
    the renderer's verdict as the oracle rather than a hand-written
    expectation, the same way the indented-code tests do.

    The FENCE row this loop used to carry moved out from under the two-way
    assertion in round 56, and the name lost "delimiter" with it -- see the
    named case below for why a fence is the one delimiter where agreement is
    no longer the property, and why that is not a regression."""
    from moziwiki.render import render_page_html  # noqa: PLC0415

    for name, content in (
        ("unclosed $$", "$$\nnever closes\n[[Real]]\n"),
        ("closed $$ then a link", "$$\nx\n$$\n\n[[Real]]\n"),
        ("link inside closed $$", "$$\n[[Real]]\n$$\n"),
        ("unclosed %%comment%%", "%%\n[[Real]]\n"),
    ):
        extracted = [link.target for link in markup.extract_wikilinks(content)]
        rendered_as_link = 'class="wikilink' in render_page_html(content, ["Real.md"])
        assert bool(extracted) is rendered_as_link, f"{name}: extractor {extracted}, renderer {rendered_as_link}"

    # An unclosed FENCE is the one delimiter where the extractor is allowed
    # to over-report, and the asymmetry is deliberate (round 56). This
    # scanner cannot tell a real top-level opener from one it invented out
    # of a list item, a raw HTML block or a closer another pass had already
    # blanked; when it invents one, running to end of document DELETED every
    # link and tag the renderer really draws below it -- a missing backlink,
    # a missing graph edge, and `move_page(rewrite_links=True)` reporting
    # success over a link it never rewrote. So the body of an unclosed fence
    # is put back, and this row buys a visible phantom instead.
    unclosed_fence = "```\n[[Real]]\n"
    assert 'class="wikilink' not in render_page_html(unclosed_fence, ["Real.md"])
    assert [link.target for link in markup.extract_wikilinks(unclosed_fence)] == ["Real"]


def test_extract_wikilinks_an_unclosed_math_block_does_not_permanently_disable_block_detection():
    # Regression guard for a confirmed MEDIUM round-41 audit finding:
    # `math_block_open`, once set True by a `$$` opener line with no
    # matching closer anywhere before EOF, used to never reset back to
    # False -- every remaining line in the document, however unrelated,
    # was then treated as inert "still inside the math span" filler
    # PERMANENTLY, collapsing everything after the opener into one giant
    # unsplit `_split_into_scan_chunks()` chunk and letting a dangling
    # `[[` before the opener pair with an unrelated `]]` inside a totally
    # unrelated LATER block (here, inside an ATX heading two blocks down).
    #
    # Verified directly against real mistune output that this renders as
    # two entirely separate, correctly-bounded blocks with NO link
    # anywhere -- the fix must match that, not just "must not raise" (the
    # older, narrower guard just above this one).
    from moziwiki.markup import _split_into_scan_chunks
    from moziwiki.render import render_page_html

    content = "$$\nopen bracket [[before\n\n# Heading]] should not merge with #tag\n"
    html = render_page_html(content, [])
    assert "<a class" not in html.split("<h1")[0]  # no link inside the first (paragraph) block
    assert extract_wikilinks(content) == []
    assert extract_tags(content) == {"tag"}
    # The scanner's own chunk boundaries must reflect mistune's real block
    # structure (at least 2 separate chunks: the "$$...[[before" paragraph,
    # then the "# Heading]]..." heading) -- not one giant unsplit chunk.
    assert len(_split_into_scan_chunks(content)) >= 2


def test_extract_wikilinks_a_real_closed_math_block_is_still_masked_correctly():
    # Companion to the regression guard above: confirms the round-41 fix
    # (only entering math-block mode when a real closer exists later in
    # the document) didn't regress the ordinary, ALREADY-working case of
    # a real, fully-closed $$ block -- its content must still be masked
    # from wikilink/tag extraction, and real content after it must still
    # scan normally.
    content = "$$\nE = mc^2\n[[NotALink]]\n$$\n[[RealLink]]\n"
    links = extract_wikilinks(content)
    assert [link.target for link in links] == ["RealLink"]


# -- regression tests for a confirmed LOW round-41 audit finding, a gap
# round 39 already documented as known-but-out-of-scope and round 41
# independently reconfirmed with a concrete repro: `_MATH_RE`'s display
# alternative non-greedily matches through the NEAREST subsequent `$$` it
# finds, with zero awareness of `_MATH_BLOCK_CLOSE_RE`'s column-0-only
# closer rule -- so once a chunk correctly stays unsplit at a leading-
# spaced FAKE closer, `_MATH_RE` could still stop short there instead of
# the true, later, column-0 closing `$$`, letting whatever's between the
# fake and real closer (still-inert LaTeX source text, per mistune's real
# block math parser) leak out as ordinary scanned text -- fixed via
# `_math_match_effective_end()` (markup.py).


def test_extract_wikilinks_a_leading_space_fake_closer_does_not_end_a_block_math_span():
    # The exact round-41 repro: a leading-space " $$" line does NOT close
    # a block math span in the real renderer (mirrors
    # `_MATH_BLOCK_CLOSE_RE`'s own column-0-only rule) -- confirmed
    # directly that mistune renders the ENTIRE span, fake closer and all,
    # as one opaque `<div class="math">` with the "[[Real]]" text inside
    # left completely unrendered as a link.
    from moziwiki.render import render_page_html

    content = "$$\nfirst line\n $$\n[[Real]] should be masked\n$$\n"
    html = render_page_html(content, [])
    assert "<a class" not in html
    assert extract_wikilinks(content) == []
    assert extract_tags(content) == set()


def test_extract_wikilinks_multiple_leading_space_fake_closers_before_the_real_one():
    # Generalizes the test above: more than one fake closer between the
    # real opener and the real (column-0) closer must all stay masked,
    # not just the first one encountered.
    content = "$$\na\n $$\nb\n  $$\nc\n[[Real]]\n$$\n"
    assert extract_wikilinks(content) == []


def test_extract_wikilinks_an_unclosed_block_with_only_fake_closers_falls_back_to_inline_math_semantics():
    # Edge case for the fix's own fallback path: when NO real (column-0)
    # closer exists anywhere in the document, `_split_into_scan_chunks()`
    # (round-41 task #102's own fix) never sets `math_block_open` True at
    # all, so mistune's real behavior here is that its BLOCK math rule
    # never activates and its INLINE math rule takes over instead --
    # which, unlike block math, has no column-0 closer restriction and
    # correctly stops at the nearest "$$" (here, the leading-space one).
    # `_math_match_effective_end()` must gracefully fall back to
    # `_MATH_RE`'s own original match end in this case (no real closer
    # found to extend to), not consume the rest of the document.
    from moziwiki.render import render_page_html

    content = "$$\n $$\nnever really closes\n[[Real]]\n"
    html = render_page_html(content, ["Real.md"])
    assert '<a class="wikilink" href="/wiki/Real">Real</a>' in html
    links = extract_wikilinks(content)
    assert [link.target for link in links] == ["Real"]


def test_extract_tags_does_not_quadratically_blow_up_on_many_closed_math_blocks():
    content = ("$$\nline\n$$\n\n" * 20_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


def test_extract_tags_does_not_quadratically_blow_up_on_one_huge_unclosed_math_block():
    content = "$$\n" + ("not closing\n" * 50_000) + "$$\n"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for a confirmed LOW round-40 audit finding: the
# round-39 nested-callout exclusion required callout_depth ==
# prev_blockquote_depth + 1 EXACTLY -- a single line opening MORE than
# one new blockquote level at once (either as the very first line of a
# fresh chunk, or as a jump from an already-open shallower depth straight
# to a much deeper one) never satisfied that exact equality, so the
# scanner treated it as an ordinary blockquote continuation instead of an
# inert callout title, leaking [[link]]/#tag from the title as phantom
# content.


def test_extract_tags_ignores_a_callout_title_opened_two_levels_at_once():
    from moziwiki.render import render_page_html

    content = "> > [!note] Title [[SecretPage]] #hiddentag\n> > body text\n"
    assert extract_tags(content) == set()
    assert extract_wikilinks(content) == []
    html = render_page_html(content, ["SecretPage.md"])
    assert "<a" not in html
    assert "Title [[SecretPage]] #hiddentag" in html


def test_extract_tags_ignores_a_callout_title_opened_three_levels_at_once():
    content = "> > > [!note] Title #hiddentag2\n> > > body\n"
    assert extract_tags(content) == set()


def test_extract_tags_ignores_a_callout_title_jumping_from_an_open_shallower_depth():
    from moziwiki.render import render_page_html

    content = "> quote\n> > > [!note] Title #hiddentag3\n"
    assert extract_tags(content) == set()
    html = render_page_html(content, [])
    assert 'class="callout' in html
    assert "#hiddentag3" in html  # literal, escaped title text -- not a live tag


def test_extract_tags_a_shallower_depth_callout_marker_is_a_lazy_continuation_not_a_fresh_block():
    # Companion regression guard: a callout-marker-shaped line at a
    # SHALLOWER depth than the currently-open blockquote is a CommonMark
    # "lazy continuation" of the deeper paragraph already in progress,
    # not a fresh block -- mistune renders it as ordinary literal
    # continuation text, so a real tag/link on that line must still be
    # found, not wrongly excluded as if it were a genuine callout title.
    from moziwiki.render import render_page_html

    content = "> > text at depth 2\n> [!note] Title #hiddentag\n"
    assert extract_tags(content) == {"hiddentag"}
    html = render_page_html(content, [])
    assert 'class="wikitag"' in html
    assert "callout" not in html


def test_extract_tags_still_finds_a_real_tag_in_a_multi_level_callouts_body():
    from moziwiki.render import render_page_html

    content = "> > [!note] Title\n> > body #realtag [[Real]]\n"
    assert extract_tags(content) == {"realtag"}
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Real"
    html = render_page_html(content, ["Real.md"])
    assert 'class="wikitag"' in html
    assert 'class="wikilink"' in html


def test_extract_tags_does_not_quadratically_blow_up_on_many_multi_level_callouts():
    content = ("> > [!note] Title\n> > body\n\n" * 20_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for a confirmed MEDIUM round-42 audit finding:
# _split_into_scan_chunks() had zero awareness that a setext-heading
# underline (a bare "==="/"---" line right after an open paragraph, no
# blank line) or a thematic break ("***"/"---"/"___") are real CommonMark
# paragraph-interrupting block boundaries -- an unclosed [[/%% span on the
# paragraph line before either was allowed to keep matching straight
# through into whatever followed, producing a phantom multi-line link/tag
# mistune's real renderer never shows. Fixed via _SETEXT_UNDERLINE_RE/
# _THEMATIC_BREAK_RE (markup.py), which mirror mistune's own
# block_parser.py SPECIFICATION patterns exactly.


def test_extract_wikilinks_a_setext_heading_underline_does_not_let_a_link_span_across_it():
    # The exact round-42 repro for "===" (setext H1).
    from moziwiki.render import render_page_html

    content = "open bracket [[before\n===\nHeading]] should not merge #tag\n"
    html = render_page_html(content, [])
    assert "<a class" not in html.split("<h1")[1].split("</h1>")[0]  # no link INSIDE the heading
    assert extract_wikilinks(content) == []
    assert extract_tags(content) == {"tag"}


def test_extract_wikilinks_a_setext_h2_underline_does_not_let_a_link_span_across_it():
    # Companion for "---" (setext H2) -- ambiguous with a thematic break,
    # but mistune's own precedence resolves it as a heading whenever a
    # paragraph is genuinely open for it to convert (confirmed directly).
    from moziwiki.render import render_page_html

    content = "open bracket [[before\n---\nHeading]] should not merge #tag\n"
    html = render_page_html(content, [])
    assert "<h2" in html
    assert extract_wikilinks(content) == []
    assert extract_tags(content) == {"tag"}


def test_extract_wikilinks_a_thematic_break_does_not_let_a_link_span_across_it():
    # The exact round-42 repro for "***" (unambiguously a thematic break
    # -- "*"/"_" characters are never a valid setext underline at all).
    from moziwiki.render import render_page_html

    content = "open bracket [[before\n***\nHeading]] should not merge #tag\n"
    html = render_page_html(content, [])
    assert "<hr" in html
    assert extract_wikilinks(content) == []
    assert extract_tags(content) == {"tag"}


def test_extract_wikilinks_a_bare_setext_underline_with_no_open_paragraph_is_ordinary_text():
    # Edge case for the fix's own scope: a setext-underline-shaped line
    # with NOTHING open before it (the very first line of a chunk) is
    # NOT a heading at all in real mistune -- confirmed directly that
    # "===\nfoo\n" renders as one ordinary two-line paragraph, since "="
    # doesn't ALSO match the thematic-break fallback mistune's own
    # parse_setex_heading tries when no paragraph is open to convert.
    # Must be completely unaffected by this fix (still one merged chunk,
    # a real link spanning both lines must still resolve normally).
    content = "===\n[[Real]]\n"
    links = extract_wikilinks(content)
    assert [link.target for link in links] == ["Real"]


def test_extract_wikilinks_a_bare_dash_underline_with_no_open_paragraph_is_a_thematic_break():
    # Companion to the test above: "-" IS also a valid thematic-break
    # character (unlike "="), so a bare "---" with nothing open before it
    # becomes an <hr> instead of merging into a paragraph -- confirmed
    # directly. The scanner must exclude it from any chunk, and a link
    # entirely on the line AFTER it must still resolve normally (not get
    # dragged into an earlier, already-closed chunk).
    content = "---\n[[Real]]\n"
    links = extract_wikilinks(content)
    assert [link.target for link in links] == ["Real"]


def test_extract_wikilinks_interior_spaced_dashes_are_always_a_thematic_break():
    # "- - -" (interior spaces between the dashes) never matches the
    # setext pattern (which requires a solid, ungapped run) -- it's
    # unconditionally a thematic break, even with an open paragraph
    # right before it, confirmed directly against real mistune output.
    content = "open bracket [[before\n- - -\nHeading]] should not merge\n"
    links = extract_wikilinks(content)
    assert links == []


def test_extract_wikilinks_a_setext_underline_lazily_continuing_a_blockquote_paragraph_is_not_a_heading():
    # Regression guard for the single most dangerous edge case this fix
    # had to get right (caught before landing by testing it directly, not
    # by trusting the "open chunk" proxy this function's other checks
    # already rely on): a BARE (non ">"-prefixed) "==="/"---" line
    # immediately following an open BLOCKQUOTE paragraph, with no blank
    # line, is a CommonMark "lazy continuation" of that SAME blockquote
    # paragraph in real mistune -- NOT a setext heading at all (mistune's
    # own parse_setex_heading explicitly excludes this exact position via
    # its lazy_line_starts check). A real link spanning the blockquote
    # line, the bare "===" line, and the line after it must still resolve
    # -- if the `not prev_was_blockquote` guard were missing, this fix
    # would have wrongly force-closed the chunk at "===", tearing the
    # link in half and silently dropping it.
    content = "> quoted [[Real\n===\nLink]] paragraph\n"
    links = extract_wikilinks(content)
    # The "===" line is genuinely literal text WITHIN the still-open
    # wikilink target here (not a boundary at all) -- confirmed directly
    # against real mistune output, whose own target character class
    # already tolerates embedded newlines.
    assert [link.target for link in links] == ["Real\n===\nLink"]


def test_extract_wikilinks_a_bare_dash_underline_still_closes_a_blockquote_lazy_continuation():
    # Companion to the test above: unlike "===", a bare "---" (or any
    # other thematic-break-shaped line) DOES still close out a lazily-
    # continued blockquote paragraph in real mistune (it always matches
    # the unconditional thematic_break rule, which has no "was a
    # paragraph open" gate at all) -- confirmed directly:
    # "> quoted paragraph\n---\nmore\n" ends the blockquote, renders a
    # real <hr>, then "more" becomes an ordinary top-level paragraph. A
    # link split across the "---" line must NOT resolve (mistune never
    # lets one span this boundary either).
    content = "> quoted [[Real\n---\nLink]] paragraph\n"
    links = extract_wikilinks(content)
    assert links == []


def test_extract_tags_does_not_quadratically_blow_up_on_many_thematic_breaks():
    content = ("para\n***\n" * 20_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


def test_extract_tags_does_not_quadratically_blow_up_on_many_setext_headings():
    content = ("para\n===\n\n" * 20_000) + "x"
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for a confirmed MEDIUM round-42 audit finding: a GFM
# table (header row + valid delimiter row, no blank line needed) can
# interrupt an open paragraph -- confirmed directly against real mistune
# output -- but _split_into_scan_chunks() had zero awareness of table
# syntax at all, so an unclosed [[/%% span on the paragraph line right
# before a table was allowed to keep matching straight THROUGH the
# table's own header/delimiter/row syntax into whatever followed it.
# Fixed via _TABLE_PIPE_ROW_RE/_TABLE_NP_ROW_RE/_TABLE_DELIMITER_ROW_RE
# (markup.py), which mirror mistune's own mistune/plugins/table.py
# patterns closely.


def test_extract_wikilinks_a_gfm_table_interrupting_a_paragraph_does_not_let_a_link_span_across_it():
    # The exact round-42 repro.
    from moziwiki.render import render_page_html

    content = "open bracket [[before\nCol1 | Col2\n---|---\nHeading]] more #tag\n"
    html = render_page_html(content, [])
    assert "<table" in html
    assert extract_wikilinks(content) == []
    assert extract_tags(content) == {"tag"}


def test_extract_wikilinks_a_well_formed_table_still_scans_real_links_and_tags_in_its_cells():
    # Companion regression guard: table CELLS genuinely DO get normal
    # inline parsing in the real renderer (confirmed directly), unlike a
    # blank line or thematic break -- this fix must not regress that
    # already-working case by excluding table content from scanning.
    content = "Col1 | Col2\n---|---\n[[Real]] | #tag\n"
    links = extract_wikilinks(content)
    assert [link.target for link in links] == ["Real"]
    assert extract_tags(content) == {"tag"}


def test_extract_wikilinks_real_content_immediately_after_a_table_still_scans_normally():
    # A table's END must also force a boundary, not just its start --
    # content immediately after a table (no blank line) is a genuinely
    # separate block in real mistune, confirmed directly.
    content = "Col1 | Col2\n---|---\na | b\nAfter]] table [[Real2]]\n"
    links = extract_wikilinks(content)
    assert [link.target for link in links] == ["Real2"]


def test_extract_wikilinks_a_line_with_a_pipe_but_no_valid_delimiter_is_not_treated_as_a_table():
    # Regression guard: a line containing "|" with no valid delimiter row
    # right after it is NOT a real table in mistune -- must stay an
    # ordinary, unsplit paragraph (a real multi-line link spanning it
    # must still resolve, matching mistune's own real behavior here).
    content = "some text | more\nnot a delimiter row\n[[Real]]\n"
    links = extract_wikilinks(content)
    assert [link.target for link in links] == ["Real"]


def test_extract_wikilinks_blockquote_text_with_a_pipe_is_not_mistaken_for_a_table():
    # Regression guard for the specific false-positive risk this fix's
    # own docstring flags: `_TABLE_NP_ROW_RE` alone would also match
    # ordinary blockquote paragraph text that merely contains a "|" --
    # the `not _BLOCKQUOTE_RE.match(line)` guard must prevent this from
    # ever being mistaken for a table start. A real link on the
    # blockquote's continuation line must still resolve normally.
    content = "> some text | more text\n> continues [[Real]]\n"
    links = extract_wikilinks(content)
    assert [link.target for link in links] == ["Real"]


def test_extract_tags_does_not_quadratically_blow_up_on_many_separate_tables():
    content = "Col | Col2\n---|---\na | b\n\n" * 20_000
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


def test_extract_tags_does_not_quadratically_blow_up_on_one_huge_table():
    content = "Col | Col2\n---|---\n" + ("a | b\n" * 50_000)
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


def test_extract_tags_does_not_quadratically_blow_up_on_many_near_miss_table_headers():
    # Adversarial: many lines that LOOK like a table header candidate
    # (contain a "|") but are never followed by a valid delimiter row --
    # each one costs a constant-time lookahead + regex check, not a
    # rescan of the remaining document.
    content = "almost | a | table\nnot a delimiter\n" * 20_000
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for a confirmed MEDIUM round-43 audit finding: the
# round-42 GFM-table-start boundary check force-closed the current chunk
# for ANY table-header-candidate line followed by a valid delimiter row,
# with no awareness that a line ALSO shaped like a list marker (ordered OR
# bullet) is NEVER a top-level table in real mistune, regardless of
# whether that marker is actually allowed to interrupt an open paragraph
# -- mistune's own `list` block rule always wins the rule-priority race
# over `table` for such a line (parsed as an ordinary list whose item
# happens to contain a NESTED table, or -- when the marker can't
# interrupt -- falls through as ordinary literal paragraph text with NO
# table forming at all). This is the MIRROR-IMAGE failure mode from every
# other fix in this section: a REAL, rendered wikilink was silently
# DROPPED (extract_wikilinks() wrongly returned []) instead of a phantom
# one being fabricated.


def test_extract_wikilinks_a_non_interrupting_ordered_list_shaped_table_header_does_not_hide_a_real_link():
    # The exact round-43 repro: "5." cannot interrupt an open paragraph
    # (CommonMark's own ordered-list start-value-1 rule), so mistune never
    # forms a list OR a table here -- the whole thing (including the
    # would-be "table" syntax) is one continuous paragraph with a single,
    # real, live (if unresolved) wikilink spanning it.
    from moziwiki.render import render_page_html

    content = "open [[before\n5. Col1 | Col2\n---|---\nafter]] #tag\n"
    html = render_page_html(content, [])
    assert "<table" not in html
    assert "<ol" not in html
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "before\n5. Col1"
    assert extract_tags(content) == {"tag"}


def test_extract_tags_a_list_shaped_table_header_is_never_treated_as_a_top_level_table():
    # Companion tests for the other three combinations verified live
    # against real mistune output: bare (no preceding paragraph) and
    # interrupt-eligible (start value 1) list-shaped table headers are
    # BOTH parsed as an ordinary list with a NESTED table inside the item
    # -- never as a top-level table -- so this scanner must never enter
    # `table_open` mode for any of them either. A hidden tag inside what
    # would (wrongly) be treated as inert table syntax must still be
    # found as a real, live tag.
    from moziwiki.render import render_page_html

    for content in (
        "5. Col1 | Col2\n---|---\n#hiddentag | row2\n",
        "1. Col1 | Col2\n---|---\n#hiddentag | row2\n",
        "para\n1. Col1 | Col2\n---|---\n#hiddentag | row2\n",
    ):
        html = render_page_html(content, [])
        assert "<ol" in html
        assert "<table" in html  # nested INSIDE the list item, not top-level
        assert extract_tags(content) == {"hiddentag"}, content


def test_extract_wikilinks_a_bullet_shaped_table_header_is_also_excluded():
    # _LIST_START_RE covers bullet markers too, not just ordered ones --
    # confirmed directly that "- Col1 | Col2" right after an open
    # paragraph is ALSO parsed as a list-with-nested-table, never a
    # top-level table, same as the ordered-marker case.
    from moziwiki.render import render_page_html

    content = "open [[before\n- Col1 | Col2\n---|---\nafter]] #tag\n"
    html = render_page_html(content, [])
    assert "<ul" in html
    links = extract_wikilinks(content)
    # "[[before" (unclosed, on the paragraph line before the list) is
    # never closed within the scanner's own chunk for that paragraph
    # (the list genuinely DOES interrupt here, per CommonMark -- a bullet
    # marker can always interrupt, no start-value restriction the way
    # ordered markers have) -- confirmed no link forms in the real
    # renderer either, matching the "[[before" text staying literal.
    assert links == []
    assert extract_tags(content) == {"tag"}


def test_extract_wikilinks_a_genuine_top_level_table_interrupt_still_works():
    # Regression guard: the round-42 fix's own ALREADY-working case (a
    # table header with no list-marker ambiguity at all) must be
    # completely unaffected by this round-43 refinement.
    content = "open bracket [[before\nCol1 | Col2\n---|---\nHeading]] more #tag\n"
    assert extract_wikilinks(content) == []
    assert extract_tags(content) == {"tag"}


def test_extract_tags_does_not_quadratically_blow_up_on_many_list_shaped_table_candidates():
    content = "5. Col1 | Col2\n---|---\nrow | row2\n\n" * 20_000
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# -- regression tests for a confirmed MEDIUM round-44 audit finding: a
# footnote-definition line (`[^1]: ...`, GFM-plugin syntax render.py's own
# _GFM_PLUGINS already enables -- live, in-use functionality) ALWAYS
# interrupts an open paragraph with no blank line needed, and mistune
# SPLICES the definition line's own text back OUT entirely, re-merging the
# paragraph text on either side into one contiguous inline-parsed span --
# so a real, live wikilink whose raw target spans across a footnote
# definition rendered as a genuine <a>, while extract_wikilinks() silently
# reported nothing (the definition line's own literal "[" breaks
# _WIKILINK_RE's target match). Fixed via _mask_footnote_definitions()
# (markup.py), which mirrors mistune's own REF_FOOTNOTE pattern to blank
# out footnote-definition spans (same length, so all offsets stay valid)
# before _scan_range() ever sees them -- _split_into_scan_chunks() itself
# needed NO changes (a bare "[^1]: ..." line doesn't match any of its
# existing boundary patterns, so the chunk was already correctly unsplit).


def test_extract_wikilinks_a_link_spanning_a_footnote_definition_is_still_found():
    # The exact round-44 repro.
    from moziwiki.render import render_page_html

    content = "See [[Target Page\n[^1]: a footnote\nName]] for more.\n"
    html = render_page_html(content, [])
    assert '<a class="wikilink' in html
    links = extract_wikilinks(content)
    assert len(links) == 1
    # Known, documented approximation (see _mask_footnote_definitions()'s
    # own docstring): the extracted target contains the blanked
    # (space-filled) footnote span verbatim, not mistune's own fully-
    # spliced-out text -- but stripped of INTERIOR whitespace runs, the
    # real page-to-page identity ("Target Page" .. "Name") is preserved.
    assert links[0].target.split() == ["Target", "Page", "Name"]


def test_extract_wikilinks_a_link_spanning_a_multiline_footnote_definition_is_still_found():
    # Companion: mistune's own REF_FOOTNOTE pattern lets a footnote
    # definition span MULTIPLE lines (indented continuation lines) --
    # confirmed directly this is spliced out in its ENTIRETY, not just
    # its first line.
    content = "See [[Target\n[^1]: line one\n    continuation of footnote\nName]] more.\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target.split() == ["Target", "Name"]


def test_extract_wikilinks_a_real_link_elsewhere_is_unaffected_by_an_unrelated_footnote():
    # Regression guard: a footnote that never intersects a wikilink at
    # all must have zero effect on ordinary link extraction.
    content = "See [[Real]] and text.[^1]\n\n[^1]: footnote body.\n"
    links = extract_wikilinks(content)
    assert [link.target for link in links] == ["Real"]


def test_extract_wikilinks_an_ordinary_multiline_link_with_no_footnote_is_unaffected():
    # Regression guard: content with no footnote syntax at all (the
    # overwhelming common case) must produce byte-identical output to
    # before this fix -- the masking fast bail-out (`"[^" not in text`)
    # must never alter or mis-detect ordinary content.
    content = "See [[Target Page\nName]] for more.\n"
    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Target Page\nName"  # untouched, no blanking applied at all


def test_extract_tags_a_hashtag_inside_a_footnote_definition_is_still_found():
    # Regression guard for `_mask_footnote_definitions()`'s own effect on
    # `extract_tags()` specifically -- found verifying this fix:
    # `extract_tags()` (unlike `extract_wikilinks()`) only ever uses
    # `_scan_real_content()`'s returned "text" ITEMS for their (start, end)
    # OFFSET RANGES, then independently re-scans `_TAG_RE` against the
    # REAL, un-masked `body` string within those ranges (see
    # `extract_tags()`'s own docstring on why: `_TAG_RE`'s lookbehind
    # needs the real preceding character, not an isolated substring's
    # position 0) -- so a footnote-definition span being blanked to
    # spaces for `_WIKILINK_RE`/`_COMMENT_RE`/`_MATH_RE` matching purposes
    # has NO effect on tag extraction at all; a #tag physically inside a
    # footnote's OWN definition text (which mistune genuinely does render,
    # live, just relocated into a separate <section class="footnotes"> at
    # the bottom of the page) is still correctly found either way.
    content = "Body text.[^1]\n\n[^1]: #hiddentag in the footnote body.\n"
    from moziwiki.render import render_page_html

    html = render_page_html(content, [])
    assert 'class="wikitag"' in html
    assert extract_tags(content) == {"hiddentag"}


# -- regression tests for a confirmed round-47 audit finding: a wikilink
# inside a footnote DEFINITION renders as a live <a class="wikilink"> in the
# page's own <section class="footnotes">, and appeared in NO graph at all.
# extract_wikilinks() reads _scan_real_content(), which scans a copy where
# _mask_footnote_definitions() has blanked the whole definition -- right for
# the SURROUNDING paragraph (round 44 above), wrong for the definition's own
# text. extract_tags() had already been given a second look at exactly those
# spans (round 47's _mask_hidden_content_in_footnote_definitions), so the two
# extractors disagreed with each other as well as with the renderer. Fixed by
# _scan_footnote_definitions(): a second, chunk-bounded pass over the same
# spans on a code-masked-but-NOT-footnote-masked copy, whose "link" items are
# merged back into the item list and re-sorted into document order.


def test_extract_wikilinks_a_link_inside_a_footnote_definition_is_found():
    # The exact round-47 repro: the renderer draws a live link, the graph
    # saw nothing.
    from moziwiki.render import render_page_html

    content = "ref[^1]\n\n[^1]: note [[Kappa]] end\n"
    assert '<a class="wikilink' in render_page_html(content, ["Kappa.md"])
    assert [link.target for link in extract_wikilinks(content)] == ["Kappa"]


def test_extract_wikilinks_a_footnote_definition_link_keeps_its_heading_and_display():
    # The definition's text is inline-parsed in full, not just matched for
    # a bare target -- `#heading|display` has to survive the second pass.
    content = "ref[^1]\n\n[^1]: see [[Kappa#Sec|disp]] end\n"
    (link,) = extract_wikilinks(content)
    assert (link.target, link.heading, link.display) == ("Kappa", "Sec", "disp")


def test_extract_wikilinks_embeds_inside_a_footnote_definition_are_found():
    # Both embed kinds render inside a definition -- an <img> for an
    # attachment, a transclusion for a note -- so both must reach the graph.
    # extract_asset_embed_targets() masks nothing and already found the
    # attachment; this is the side that did not.
    content = "ref[^1]\n\n[^1]: chart ![[diagram.png]] and ![[Kappa]] end\n"
    links = extract_wikilinks(content)
    assert [(link.target, link.is_embed) for link in links] == [("diagram.png", True), ("Kappa", True)]


def test_extract_wikilinks_a_footnote_definitions_code_and_comments_stay_dead():
    # The second pass scans a CODE-MASKED copy and resolves comments the
    # same way the main pass does, so a definition's interior obeys the
    # same rules as the rest of the page -- confirmed against the renderer,
    # which emits no link for either of these.
    from moziwiki.render import render_page_html

    content = "ref[^1]\n\n[^1]: code `[[Kappa]]` and %%[[Zeta]]%% end\n"
    assert '<a class="wikilink' not in render_page_html(content, ["Kappa.md", "Zeta.md"])
    assert extract_wikilinks(content) == []


def test_extract_wikilinks_a_footnote_definition_link_cannot_cross_a_blank_line():
    # _REF_FOOTNOTE_RE's continuation part allows blank lines, so a
    # definition's own SPAN can contain one -- but mistune block-parses that
    # text, so a `[[` crosses a blank line inside a definition no more than
    # anywhere else. This is why the second pass intersects each span with
    # _split_into_scan_chunks(); scanning the span whole invents this link.
    from moziwiki.render import render_page_html

    content = "ref[^1]\n\n[^1]: a [[Kap\n\n more Kappa]] x\n"
    assert '<a class="wikilink' not in render_page_html(content, [])
    assert extract_wikilinks(content) == []


def test_extract_wikilinks_a_backticked_line_is_not_turned_into_a_footnote_definition():
    # The second pass takes its spans from the RAW text, the same matches
    # the mask blanks. Deriving them from the code-masked copy instead
    # fabricates a definition here -- this line does not start with `[^`, so
    # mistune reads an ordinary paragraph -- and counts the link twice.
    content = "`a`[^1]: see [[Kappa]] here\n"
    assert [link.target for link in extract_wikilinks(content)] == ["Kappa"]


def test_retarget_rewrites_a_link_inside_a_footnote_definition_and_one_after_it():
    """Ordering, not just reachability. `retarget_wikilinks()` applies its
    edits in `reversed()` order, which is only valid while they ascend --
    and the definition pass produces items out of order by construction.
    Without the merge sort this came back as `ref[^1] aNew Page[[Old]]`."""
    content = "[^1]: see [[Old]] end\n\nref[^1] and [[Old]] here\n"

    out, count = markup.retarget_wikilinks(
        content,
        old_path="Old.md",
        new_path="New Page.md",
        path_index=_index("Old.md"),
        link_index=_index("New Page.md"),
    )

    assert count == 2
    assert out == "[^1]: see [[New Page]] end\n\nref[^1] and [[New Page]] here\n"


def test_retarget_leaves_a_footnote_definition_byte_exact_around_the_link():
    # The rewrite is by character offset into the ORIGINAL text, and the
    # second pass reports offsets into that same string (it scans a
    # SAME-LENGTH masked copy) -- so the definition's own marker,
    # continuation indent and CRLF line endings all have to survive intact.
    content = "ref[^1]\r\n\r\n[^1]: line one [[Old.md#H|D]]\r\n    continuation\r\n"

    out, count = markup.retarget_wikilinks(
        content,
        old_path="Old.md",
        new_path="New.md",
        path_index=_index("Old.md"),
        link_index=_index("New.md"),
    )

    assert count == 1
    assert out == "ref[^1]\r\n\r\n[^1]: line one [[New.md#H|D]]\r\n    continuation\r\n"


def test_extract_wikilinks_does_not_quadratically_blow_up_on_many_footnotes():
    # The link pass now walks chunks against definition spans; both lists
    # ascend, so it is a merge-join. The obvious nested-loop form is
    # quadratic on exactly this shape -- the same document the tag guard
    # below uses, measured at 42s before the merge-join.
    content = "".join(f"para{i}.[^{i}]\n\n[^{i}]: footnote {i} body.\n\n" for i in range(20_000))
    start = time.process_time()
    extract_wikilinks(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


def test_extract_tags_does_not_quadratically_blow_up_on_many_footnotes():
    content = "".join(f"para{i}.[^{i}]\n\n[^{i}]: footnote {i} body.\n\n" for i in range(20_000))
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


def test_extract_tags_does_not_quadratically_blow_up_on_many_near_miss_footnote_markers():
    content = "text [^not-a-def text [^another text\n" * 20_000
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


# --- frontmatter aliases (docs/SPEC.md §8) --------------------------------


@pytest.mark.parametrize(
    ("frontmatter", "expected"),
    [
        ('aliases: ["System Overview"]', ["System Overview"]),
        ("aliases:\n  - System Overview\n  - 시스템 개요", ["System Overview", "시스템 개요"]),
        ("aliases: System Overview", ["System Overview"]),  # bare scalar
        ("aliases: A, B", ["A", "B"]),  # comma-separated scalar
        ("aliases: []", []),
        ("aliases:", []),
        ("title: no aliases here", []),
    ],
)
def test_extract_aliases_accepts_every_shape_obsidian_does(frontmatter: str, expected: list[str]):
    """Same shape handling as `tags:` -- YAML list, bare scalar, or a
    comma-separated string -- because real vaults contain all three."""
    assert markup.extract_aliases(f"---\n{frontmatter}\n---\nbody\n") == expected


def test_extract_aliases_drops_blank_entries_rather_than_inventing_none():
    """A blank list item parses to Python `None`. Handed to `str()` it would
    become the literal four-character alias "None" -- a name nothing in the
    wiki declared, silently resolvable. Same guard `_frontmatter_tags` has."""
    assert markup.extract_aliases('---\naliases:\n  - A\n  -\n  - "  "\n  - B\n---\n') == ["A", "B"]


def test_extract_aliases_skips_list_and_dict_entries():
    """The YAML anchor/alias blowup guard (see `_frontmatter_tags`'s comment):
    `str()` on a nested structure is the exponential-materialization vector,
    so a non-scalar entry is skipped before `str()` ever touches it."""
    assert markup.extract_aliases("---\naliases:\n  - [nested, list]\n  - ok\n---\n") == ["ok"]


def test_extract_aliases_deduplicates_but_keeps_declaration_order():
    assert markup.extract_aliases('---\naliases: ["B", "A", "B"]\n---\n') == ["B", "A"]


def test_extract_aliases_normalizes_to_nfc():
    """An alias typed in one Unicode composition has to match a link typed in
    another -- the same fix wikilink targets and tags already have. This wiki's
    aliases are largely Korean, which is exactly where editors disagree."""
    nfd = unicodedata.normalize("NFD", "시스템")
    assert markup.extract_aliases(f'---\naliases: ["{nfd}"]\n---\n') == [unicodedata.normalize("NFC", "시스템")]


def test_build_alias_index_maps_every_alias_to_its_page():
    pages = [
        ("docs/System-Overview.md", '---\naliases: ["System Overview", "SO"]\n---\n'),
        ("docs/Other.md", "no frontmatter\n"),
    ]
    assert markup.build_alias_index(pages) == {
        "System Overview": ["docs/System-Overview.md"],
        "SO": ["docs/System-Overview.md"],
    }


def test_build_alias_index_keeps_every_page_claiming_a_shared_alias():
    """Two pages declaring the same alias is a typo an author fixes, not a
    corruption to reject at read time -- so both are kept and
    `resolve_target_path` breaks the tie deterministically, the same way it
    already does for two pages sharing a basename."""
    pages = [("b.md", '---\naliases: ["Shared"]\n---\n'), ("a.md", '---\naliases: ["Shared"]\n---\n')]

    index = markup.build_alias_index(pages)

    assert sorted(index["Shared"]) == ["a.md", "b.md"]
    assert markup.resolve_target_path("Shared", {}, lambda: index) == "a.md"  # min(), deterministic


def test_resolve_target_path_falls_back_to_aliases():
    path_index = markup.build_target_index(["System-Overview.md"])
    alias_index = markup.build_alias_index([("System-Overview.md", '---\naliases: ["System Overview"]\n---\n')])

    assert markup.resolve_target_path("System Overview", path_index, lambda: alias_index) == "System-Overview.md"
    # A declared alias wins over GitHub's dash/space equivalence.
    other = markup.build_alias_index([("Other.md", '---\naliases: ["System Overview"]\n---\n')])
    assert markup.resolve_target_path("System Overview", path_index, lambda: other) == "Other.md"
    assert markup.resolve_target_path("System Overview", path_index) == "System-Overview.md"


def test_resolve_target_path_prefers_a_real_filename_over_an_alias():
    """A page whose FILENAME is the target must win over a different page that
    merely claims it as an alias -- otherwise declaring an alias could hijack
    links that already point somewhere real."""
    path_index = markup.build_target_index(["Target.md", "Impostor.md"])
    alias_index = markup.build_alias_index([("Impostor.md", '---\naliases: ["Target"]\n---\n')])

    assert markup.resolve_target_path("Target", path_index, lambda: alias_index) == "Target.md"


def test_alias_lookup_is_by_name_not_filename():
    """An alias is a NAME, so `[[System Overview]]` matches it and
    `[[System Overview.md]]` -- a claim about a file -- does not."""
    alias_index = markup.build_alias_index([("x.md", '---\naliases: ["System Overview"]\n---\n')])

    assert markup.resolve_target_path("System Overview", {}, lambda: alias_index) == "x.md"
    assert markup.resolve_target_path("System Overview.md", {}, lambda: alias_index) is None


def test_alias_index_is_not_built_when_the_filename_resolves():
    """The whole reason `AliasIndex` is a thunk: building it means reading
    every page in the wiki, and that must not land on the page-render path
    for links that resolve by filename -- which is nearly all of them."""
    calls = []

    def thunk():
        calls.append(1)
        return {}

    path_index = markup.build_target_index(["Real.md"])
    assert markup.resolve_target_path("Real", path_index, thunk) == "Real.md"
    assert calls == [], "filename hit must not trigger the wiki-wide alias scan"

    assert markup.resolve_target_path("Missing", path_index, thunk) is None
    assert calls == [1], "a filename miss is what pays for the scan"


# --- code is not content: the extractors must agree with the renderer ----
#
# mistune gives code precedence over every inline rule, so a wikilink or a
# tag in backticks renders as literal `<code>` text. These extractors are a
# raw regex scan that did not know about code, so the same span counted as a
# real link -- it reached the wiki-wide link graph as an unresolved target
# while the page rendered perfectly. Found by writing a page that documents
# this wiki's own syntax: four phantom "missing pages" appeared in /graph.


@pytest.mark.parametrize(
    "content",
    [
        "`[[InCode]]`",
        "``[[InCode]]``",  # a doubled backtick run
        "text `[[InCode]]` text",
        "```\n[[InCode]]\n```",
        "~~~\n[[InCode]]\n~~~",
        "```python\n[[InCode]]\n```",  # info string on the fence
        # An UNCLOSED fence used to be a row here. It is now a deliberate
        # phantom instead -- see
        # `test_an_unclosed_math_or_comment_delimiter_leaves_the_extractor_agreeing_with_the_renderer`,
        # which took the coverage over as a named case. Flipping it in place
        # was not possible: the body below asserts `== []` for every row.
    ],
)
def test_a_wikilink_inside_code_is_not_extracted(content: str):
    assert markup.extract_wikilinks(content) == []


@pytest.mark.parametrize(
    "content",
    [
        "`#in_code` and #real",
        "```\n#in_code\n```\n\n#real",
        "~~~\n#in_code\n~~~\n\n#real",
    ],
)
def test_a_tag_inside_code_is_not_extracted(content: str):
    """`extract_tags` re-scans the document rather than reading spans out of
    `_scan_real_content`, so it needs the masked view explicitly -- fixing
    only the wikilink side would have left this half broken."""
    assert markup.extract_tags(content) == {"real"}


def test_real_links_and_tags_around_code_still_survive():
    """The failure mode to fear here is the opposite one: masking too much
    and silently DROPPING a real link, which no one would notice."""
    content = "`code` [[Real]] `code` #real\n\n```\n[[Hidden]] #hidden\n```\n\n[[Real2]]"

    assert [link.target for link in markup.extract_wikilinks(content)] == ["Real", "Real2"]
    assert markup.extract_tags(content) == {"real"}


def test_a_backtick_run_does_not_swallow_across_a_blank_line():
    """CommonMark ends a paragraph at a blank line, so an unterminated
    backtick cannot turn the rest of the document into code. Caught by an
    existing math regression test when the first version of this masking
    used a plain DOTALL `.+?`."""
    content = "`open [[Link]]\n\nclose` [[After]]"

    assert [link.target for link in markup.extract_wikilinks(content)] == ["Link", "After"]


def test_masking_preserves_offsets_so_neighbouring_spans_still_resolve():
    """The masks are length-preserving by contract -- `_scan_real_content`
    indexes the masked copy with offsets computed from the real text. A
    mask that changed length would corrupt every span after it rather than
    fail visibly."""
    content = "%%comment%% `code` [[Target#Heading|shown]] $x$ #tag"

    links = markup.extract_wikilinks(content)

    assert [(link.target, link.heading, link.display) for link in links] == [("Target", "Heading", "shown")]
    assert markup.extract_tags(content) == {"tag"}


# --- heading ids must match what a [[Page#Heading]] link slugifies to ----


def test_a_heading_containing_a_wikilink_slugifies_to_its_visible_text():
    """This wiki's own imported content writes decision headings as
    `### [[#D1. Title|D1]]. Title` -- a self-link plus the title. Stripping
    only the brackets left BOTH the link target and its display text in the
    slug (`d1-titled1-title`), while a `[[Page#D1. Title]]` link pointing at
    it slugified to `d1-title`. Every such anchor was dead, across ~110
    pages, silently."""
    from moziwiki.render import slugify_heading

    heading = "[[#D1. Only Once|D1]]. Only Once"

    assert slugify_heading(heading) == slugify_heading("D1. Only Once")
    assert slugify_heading(heading) == "d1-only-once"


@pytest.mark.parametrize(
    ("heading", "expected"),
    [
        ("[[Page|Shown]]", "shown"),  # display wins
        ("[[Page]]", "page"),  # no display: the target is what's shown
        ("[[#Section]]", "section"),  # same-document anchor
        ("![[Embed]] after", "embed-after"),
        ("plain heading", "plain-heading"),  # unchanged
    ],
)
def test_slugify_reduces_a_wikilink_to_what_a_reader_sees(heading: str, expected: str):
    from moziwiki.render import slugify_heading

    assert slugify_heading(heading) == expected


# -- round 45: the extractor/renderer code agreement, four gaps -------------
#
# Every test below asserts the SAME invariant from a different angle: what
# `extract_wikilinks()`/`extract_tags()` report has to match what
# `render.py` actually emits. A mismatch in the "extractor sees more"
# direction is a phantom node in the wiki-wide graph; in the "extractor
# sees less" direction it silently deletes a real link from
# `PageRead.links`/`get_backlinks()`/`get_link_graph()`, which this module
# treats as the strictly worse of the two.


def _rendered_link_targets(content: str, known: list[str]) -> list[str]:
    """The page-to-page wikilinks `render.py` really emits for `content`.

    Same-note anchors (`href` starting with "#") are excluded on purpose:
    `_WIKILINK_RE` deliberately does not extract those (they are not a
    relationship between two pages -- see its own comment), so counting
    them here would compare two things that are meant to differ.
    """
    import re as _re

    from moziwiki.render import render_page_html

    hrefs = _re.findall(r'<a class="wikilink[^"]*" href="([^"]*)"', render_page_html(content, known))
    return [h for h in hrefs if not h.startswith("#")]


def test_wikilink_heading_may_contain_brackets():
    """A heading containing bracketed prose is a real link, not literal text.

    Round 13 excluded `[` from all three of target/heading/display to kill
    a ReDoS, but only `target`'s exclusion is what makes the unterminated
    `[[` case fail fast -- and the blanket version silently killed a shape
    this wiki's own content uses (wiki_data/linkbrain/Agent-Slug-Naming.md:
    ``[[Project-Goal#2.1 제품 문서의 `[확인됨]` 표기 전수 대조|§2.1]]``).
    Neither the extractor nor the renderer matched it, so the link was
    absent from the graph AND the reader was shown raw `[[...]]` source.
    """
    content = "see [[Page#a `[x]` b|shown]] here"

    links = extract_wikilinks(content)
    assert len(links) == 1
    assert links[0].target == "Page"
    assert links[0].heading == "a `[x]` b"
    assert links[0].display == "shown"
    assert _rendered_link_targets(content, ["Page.md"]) == ["/wiki/Page#a-x-b"]


def test_wikilink_heading_still_ends_at_the_first_double_bracket():
    """The tempered classes admit a LONE bracket, never `]]` -- that is
    still the terminator, so `[[Budget#]]`'s empty heading and a trailing
    `]` outside the link both keep behaving exactly as before."""
    assert extract_wikilinks("[[Budget#]]")[0].heading is None
    assert extract_wikilinks("[[a]]]")[0].target == "a"


def test_code_span_does_not_reach_across_a_block_boundary():
    """An unpaired backtick must not pair with one in a different block.

    `_CODE_SPAN_RE` refused only to cross a BLANK line, but a heading, a
    blockquote, a list item and a thematic break all end a paragraph too --
    and mistune runs its inline parser once per block, so a backtick can
    never pair across one. Two stray backticks (ordinary in prose that
    mentions the ` character) used to blank every link between them.
    """
    for interrupter in ("# Head", "> quote", "- item", "---"):
        content = f"`\n{interrupter}\n[[Target]]\n`\n"
        assert [link.target for link in extract_wikilinks(content)] == ["Target"], interrupter
        assert _rendered_link_targets(content, ["Target.md"]) == ["/wiki/Target"], interrupter


def test_code_span_closer_must_be_a_run_of_exactly_the_same_length():
    """CommonMark §6.1: a one-backtick opener cannot close on the second
    backtick of a ``` `` ``` pair. Without the matching lookbehinds, it did
    -- and swallowed a real link on the way there."""
    content = "a`b then [[Target]] then ``x``\n"
    assert [link.target for link in extract_wikilinks(content)] == ["Target"]
    assert _rendered_link_targets(content, ["Target.md"]) == ["/wiki/Target"]


def test_backslash_escaped_backtick_does_not_open_a_code_span():
    r"""`\`` is literal text, so it cannot pair with a later stray backtick
    -- a real shape in a wiki that documents its own markup."""
    content = "type \\` then [[Target]] then ` alone\n"
    assert [link.target for link in extract_wikilinks(content)] == ["Target"]
    assert _rendered_link_targets(content, ["Target.md"]) == ["/wiki/Target"]


def test_escaped_link_and_tag_markers_are_not_extracted():
    r"""An escaped delimiter is literal text to the renderer, so it must not
    be a link/tag here either. `\\[[Target]]` (an escaped BACKSLASH, then a
    real link) still is one -- the odd/even rule the neighbouring
    even-backslash test already pins."""
    assert extract_wikilinks("\\[[Target]]") == []
    assert extract_tags("\\#tag") == set()
    assert [link.target for link in extract_wikilinks("\\\\[[Target]]")] == ["Target"]


def test_fenced_code_is_masked_when_opened_on_a_list_marker_line():
    """```` - ```py ```` opens a fence CommonMark-legally, but the old
    `^ {0,3}` anchor skipped the opener and then matched the block's own
    CLOSING fence as one -- leaving the code between them scannable."""
    content = "- ```\n  [[Target]] #tag\n  ```\n"
    assert extract_wikilinks(content) == []
    assert extract_tags(content) == set()
    assert _rendered_link_targets(content, ["Target.md"]) == []


def test_fenced_code_is_masked_inside_a_nested_blockquote():
    """Fences nest inside blockquotes and callouts at any depth. Single-level
    used to be covered only by ACCIDENT (the whole-document code-span pass
    happened to pair the two fence lines); confining that pass to one block
    removed the accident, so this coverage has to be real."""
    for quoted in ("> ```\n> [[Target]] #tag\n> ```\n", "> > ```\n> > [[Target]] #tag\n> > ```\n"):
        assert extract_wikilinks(quoted) == [], quoted
        assert extract_tags(quoted) == set(), quoted
        assert _rendered_link_targets(quoted, ["Target.md"]) == [], quoted


def test_a_list_fence_masks_only_when_it_is_properly_closed():
    """The list-fence bound errs toward masking too LITTLE, on purpose.

    Where a list-opened fence actually ends in mistune follows no single
    simple rule (a column-0 line lazily continues it; a blank line or a
    thematic break ends it), and every run-to-EOF model of that traded the
    phantom this fixes for the strictly worse DROP. So an unclosed or
    dedented one is left unmasked -- and the link after a properly closed
    one, which mistune really does render, survives either way.
    """
    closed = "- ```\n  code\n  ```\ntext [[Target]] here\n"
    assert [link.target for link in extract_wikilinks(closed)] == ["Target"]
    assert _rendered_link_targets(closed, ["Target.md"]) == ["/wiki/Target"]

    ended = "- ```\ncode\n\ntext [[Target]] here\n"
    assert [link.target for link in extract_wikilinks(ended)] == ["Target"]
    assert _rendered_link_targets(ended, ["Target.md"]) == ["/wiki/Target"]

    # "Unmasked" is what this test's own name claims, and neither body
    # above could see the shape that broke it -- round 49. A list-opened
    # fence is invisible to `_FENCE_OPEN_RE`'s `^ {0,3}` anchor, so the
    # line scanner walked into the block's BODY and read the first
    # fence-shaped line in it (ordinary two-space list indentation is well
    # inside that anchor) as a fresh TOP-LEVEL opener. Nothing closed it,
    # and every remaining line of the page was blanked: three real links
    # and two real tags gone from the graph, backlinks, `/tags/<tag>` and
    # `move_page()`'s rewrite, on exactly the page this masking exists for
    # -- one documenting this wiki's own fence syntax.
    for name, over in {
        "tilde body line": "Notes:\n\n- ```\n  ~~~\n\n## Later\n\nSee [[Target]] #tone\n",
        "backtick body line": "Notes:\n\n- ~~~\n  ```\n\n## Later\n\nSee [[Target]] #tone\n",
        "column-0 line lazily continuing it": "- ```\n  ~~~\n<pre>y</pre>\n  ~~~\n## Later [[Target]] #tone\n",
        "an explicit closer at column 0": "- ```\n5. item\nSee [[Target]] #tone\n```\n",
    }.items():
        assert _rendered_link_targets(over, ["Target.md"]) == ["/wiki/Target"], name
        assert [link.target for link in extract_wikilinks(over)] == ["Target"], name
        assert extract_tags(over) == {"tone"}, name


def test_leaving_a_blockquote_ends_its_fence():
    """A fence opened inside `>` ends when the quote does, so the
    un-quoted line after it is ordinary content carrying a real link."""
    content = "> ```\n> code\nplain [[Target]] here\n"
    assert [link.target for link in extract_wikilinks(content)] == ["Target"]
    assert _rendered_link_targets(content, ["Target.md"]) == ["/wiki/Target"]


def test_wikilink_keeps_its_own_backticks_rather_than_being_masked_as_code():
    """mistune's inline scan is LEFTMOST-match: `[[` comes before the
    backtick, so the wikilink rule claims the whole span and its backticks
    stay literal. Masking inside it mangled the heading -- and, once
    brackets were allowed there, invented a link the renderer never made."""
    links = extract_wikilinks("[[Page#a `b` c]]")
    assert len(links) == 1
    assert links[0].heading == "a `b` c"


def test_raw_html_block_content_is_not_scanned():
    """A block-level HTML tag's content is raw HTML, never inline markdown,
    so mistune renders `[[Target]]` inside one as literal escaped text. An
    INLINE tag (`<span>`) is not a block and its content still is markdown
    -- the distinction comes from mistune's own BLOCK_TAGS."""
    assert extract_wikilinks("<div>\n[[Target]]\n</div>\n") == []
    assert [link.target for link in extract_wikilinks("<span>[[Target]]</span>\n")] == ["Target"]


def test_code_masking_stays_length_preserving():
    """Every masking pass feeds `_scan_range()`, which indexes the masked
    copy with offsets computed from the REAL text -- so a pass that changed
    the length would silently misreport every span after it."""
    for content in (
        "`a`\n# Head\n- ```\n  x\n  ```\n> ```\n> y\n> ```\n\\`\n<div>\nz\n</div>\n[[T]]\n",
        "```\nunclosed\n",
        "~~~\ntilde\n~~~\n",
    ):
        assert len(markup._mask_code(content)) == len(content), repr(content)


# --- retarget_wikilinks: the link half of a page move ----------------------


def _index(*paths: str) -> dict[str, list[str]]:
    return markup.build_target_index(list(paths))


def test_retarget_rewrites_both_suffixed_and_bare_forms():
    """`[[Old]]` and `[[Old.md]]` resolve identically, so both must move --
    and each keeps the form its author chose. Which one a page uses is the
    author's; a move is not the moment to normalize it."""
    out, n = markup.retarget_wikilinks(
        "See [[Old]] and [[Old.md]].",
        old_path="Old.md",
        new_path="New.md",
        path_index=_index("Old.md"),
    )

    assert out == "See [[New]] and [[New.md]]."
    assert n == 2


def test_retarget_preserves_heading_display_embed_and_inner_whitespace():
    """Only the target is this function's business. Everything else in the
    link is the author's text."""
    out, _ = markup.retarget_wikilinks(
        "[[Old#Section]] ![[Old]] [[Old|옛 이름]] [[  Old  ]]",
        old_path="Old.md",
        new_path="New.md",
        path_index=_index("Old.md"),
    )

    assert out == "[[New#Section]] ![[New]] [[New|옛 이름]] [[  New  ]]"


@pytest.mark.parametrize(
    "content",
    [
        "Inline `[[Old]]` code span.",
        "```\n[[Old]]\n```\n",
        "~~~\n[[Old]]\n~~~\n",
        "A %%[[Old]]%% comment.",
        "Math $[[Old]]$ span.",
    ],
)
def test_retarget_leaves_links_that_are_not_links_alone(content: str):
    """The whole reason this goes through `_scan_real_content()` instead of
    `str.replace()`: a page that DOCUMENTS a link (this wiki has several)
    is exactly the page most likely to mention a name being moved, and
    corrupting its examples would be a silent content bug."""
    out, n = markup.retarget_wikilinks(
        content,
        old_path="Old.md",
        new_path="New.md",
        path_index=_index("Old.md"),
    )

    assert out == content
    assert n == 0


def test_retarget_does_not_touch_frontmatter():
    """`extract_wikilinks()` does not scan frontmatter (a wikilink-shaped
    property value is never rendered as a link), and `get_backlinks()` --
    which decides which pages reach this function -- does not count it. A
    rewriter that disagreed with both would edit a link nothing else in the
    app believes exists."""
    out, n = markup.retarget_wikilinks(
        "---\nrelated: [[Old]]\n---\nbody [[Old]]\n",
        old_path="Old.md",
        new_path="New.md",
        path_index=_index("Old.md"),
    )

    assert out == "---\nrelated: [[Old]]\n---\nbody [[New]]\n"
    assert n == 1


def test_retarget_ignores_links_to_other_pages():
    out, n = markup.retarget_wikilinks(
        "[[Other]] and [[Ghost]] and [[Old]]",
        old_path="Old.md",
        new_path="New.md",
        path_index=_index("Old.md", "Other.md"),
    )

    assert out == "[[Other]] and [[Ghost]] and [[New]]"
    assert n == 1


def test_retarget_writes_the_bare_name_while_it_is_unambiguous():
    """Wikilink resolution keys on FILENAME, not path (Obsidian's rule, see
    resolve_target_path), so a page moved between folders without being
    renamed needs no link edits at all -- as long as its name still belongs
    to it alone.

    `link_index` is the wiki as it is AFTER the move and `path_index` is
    what the old links still resolve against; passing them separately is
    the caller's job, and is what stops the departed path from counting as
    a rival for its own basename."""
    same_name, n = markup.retarget_wikilinks(
        "[[Old]]",
        old_path="a/Old.md",
        new_path="b/deeper/Old.md",
        path_index=_index("a/Old.md"),
        link_index=_index("b/deeper/Old.md"),
    )
    assert same_name == "[[Old]]"
    assert n == 1  # matched and rewritten, to identical text

    renamed, _ = markup.retarget_wikilinks(
        "[[Old]]",
        old_path="a/Old.md",
        new_path="b/New.md",
        path_index=_index("a/Old.md"),
        link_index=_index("b/New.md"),
    )
    assert renamed == "[[New]]"


def test_retarget_qualifies_the_path_when_the_bare_name_is_ambiguous():
    """Obsidian's "Shortest path when possible", and the case that makes it
    load-bearing: moving a page to a name another page already has. A bare
    `[[Meeting]]` would still WORK -- it would just point at the other
    page, with no red link to notice and nothing for check-links to say."""
    out, _ = markup.retarget_wikilinks(
        "see [[Draft]]",
        old_path="Draft.md",
        new_path="projects/Meeting.md",
        path_index=_index("Draft.md", "archive/Meeting.md", "projects/Meeting.md"),
        link_index=_index("archive/Meeting.md", "projects/Meeting.md"),
    )

    assert out == "see [[projects/Meeting]]"


def test_shortest_link_target_qualifies_both_sides_of_a_collision():
    """Not "shortest that happens to resolve correctly" -- shortest that
    names the page ALONE. With two `Meeting.md` pages a bare link resolves
    to whichever sorts first, so the weaker test would leave that one bare
    and let deleting its rival silently re-point every such link."""
    index = _index("archive/Meeting.md", "projects/Meeting.md", "Solo.md")

    assert markup.shortest_link_target("archive/Meeting.md", index) == "archive/Meeting"
    assert markup.shortest_link_target("projects/Meeting.md", index) == "projects/Meeting"
    assert markup.shortest_link_target("Solo.md", index) == "Solo"


def test_shortest_link_target_falls_back_to_the_full_path_when_no_suffix_is_unique():
    """The branch the docstring's "unambiguously" promise does not cover,
    pinned in round 47. A page whose full path is ANOTHER page's suffix owns
    no unique key -- for a root-level page the full path IS the basename --
    so the loop finds nothing and the fallback returns the full path
    untested. It is still exactly right, for a reason that lives in
    `resolve_target_path()`: an exact full-path match beats a suffix match.
    Every other collision test here uses two NESTED pages, which is the
    arrangement that never reaches this line."""
    index = _index("Meeting.md", "projects/Meeting.md")

    assert index["Meeting.md"] == ["Meeting.md", "projects/Meeting.md"]  # no spelling names it alone
    assert markup.shortest_link_target("Meeting.md", index) == "Meeting"
    assert resolve_target_path("Meeting", index) == "Meeting.md"

    deeper = _index("notes/Foo.md", "a/notes/Foo.md")
    assert markup.shortest_link_target("notes/Foo.md", deeper) == "notes/Foo"
    assert resolve_target_path("notes/Foo", deeper) == "notes/Foo.md"


def test_shortest_link_target_cannot_name_one_composition_twin_over_the_other():
    """The one case where the fallback's answer really does resolve
    elsewhere, and the reason it still returns rather than raises: no return
    value would do better. An NFC and an NFD spelling of one name are two
    files on a composition-preserving filesystem (ext4, the deployment
    target -- `ambiguous_targets()` reports exactly this), and both
    `build_target_index()` and `resolve_target_path()` normalize to NFC, so
    EVERY spelling of either twin resolves to whichever comes first in index
    order. Pinned so the documented exception is measured, not just
    described."""
    nfc = unicodedata.normalize("NFC", "café.md")
    nfd = unicodedata.normalize("NFD", "café.md")
    index = _index(*sorted([nfc, nfd]))

    winner = sorted([nfc, nfd])[0]
    assert {resolve_target_path(spelling, index) for spelling in (nfc, nfd, nfc[:-3], nfd[:-3])} == {winner}
    # Each twin gets its own spelling back -- and both of them, whichever
    # page they were asked for, name the same one page.
    for twin in (nfc, nfd):
        assert resolve_target_path(markup.shortest_link_target(twin, index), index) == winner


def test_shortest_link_target_uses_an_intermediate_suffix_when_that_is_enough():
    """`[[b/Deep]]` for `a/b/Deep.md` -- the shortest form that names the
    page alone, which is the whole point of "shortest path when possible".
    Before intermediate suffixes were indexed this had to jump straight to
    the full path: correct, but longer than Obsidian would write."""
    index = _index("a/b/Deep.md", "other/Deep.md")

    target = markup.shortest_link_target("a/b/Deep.md", index)

    assert target == "b/Deep"
    assert markup.resolve_target_path(target, index) == "a/b/Deep.md"


def test_an_intermediate_suffix_resolves():
    index = _index("a/b/Deep.md", "other/Deep.md", "Solo.md")

    assert markup.resolve_target_path("b/Deep", index) == "a/b/Deep.md"
    assert markup.resolve_target_path("other/Deep", index) == "other/Deep.md"
    assert markup.resolve_target_path("a/b/Deep", index) == "a/b/Deep.md"
    assert markup.resolve_target_path("Solo", index) == "Solo.md"


def test_an_exact_full_path_beats_a_page_that_merely_ends_with_it():
    """One page's full path can be another's suffix. `[[notes/Foo]]` spells
    out the first page completely while only ending the second, so it must
    name the first -- Obsidian's longest-match rule. A bare `min()` over
    the candidates picks `a/notes/Foo.md` here, silently pointing a
    fully-qualified link at a different page than the one it spells."""
    index = _index("notes/Foo.md", "a/notes/Foo.md")

    assert markup.resolve_target_path("notes/Foo", index) == "notes/Foo.md"
    assert markup.resolve_target_path("a/notes/Foo", index) == "a/notes/Foo.md"
    # a genuinely ambiguous bare name is still settled by min(), unchanged
    assert markup.resolve_target_path("Foo", index) == "a/notes/Foo.md"


def test_retarget_leaves_alias_links_alone():
    """An alias travels with the page in its own frontmatter, so an alias
    link keeps working across a move untouched. Rewriting it into a
    filename would destroy the author's chosen wording to fix a link that
    was never broken. The alias index describes the wiki after the move."""
    out, n = markup.retarget_wikilinks(
        "[[System Overview]] and [[System-Overview]]",
        old_path="System-Overview.md",
        new_path="Architecture.md",
        path_index=_index("System-Overview.md"),
        alias_index=lambda: {"System Overview": ["Architecture.md"]},
    )

    assert out == "[[System Overview]] and [[Architecture]]"
    assert n == 1


def test_retarget_follows_github_wiki_links():
    """Every spelling the renderer accepts as a link has to survive a move."""
    out, n = markup.retarget_wikilinks(
        "[a](Old-Page) [b](Old%20Page.md#sec) [c](<Old Page>) [[text|Old-Page#sec]] [[Old Page]] "
        "`[d](Old-Page)` [e](Other) [f](https://x.io/Old-Page) ![g](Old-Page) [h [[Old-Page]] i](Old-Page)",
        old_path="Old-Page.md",
        new_path="새 (문서).md",
        path_index=_index("Old-Page.md", "Other.md"),
        link_index=_index("새 (문서).md", "Other.md"),
    )

    assert out == (
        "[a](새%20%28문서%29) [b](새%20%28문서%29.md#sec) [c](<새%20%28문서%29>) [[text|새 (문서)#sec]] [[새 (문서)]] "
        "`[d](Old-Page)` [e](Other) [f](https://x.io/Old-Page) ![g](Old-Page) [h [[새 (문서)]] i](새%20%28문서%29)"
    )
    assert n == 7


def test_retarget_leaves_a_relative_md_link_whose_name_is_shared():
    """`[x](b.md)` is resolved by the browser when two pages are called that,
    so which page it means is not known here."""
    index = _index("b.md", "a/b.md")
    assert markup.retarget_wikilinks("[x](b.md)", old_path="a/b.md", new_path="c.md", path_index=index)[1] == 0


def test_the_markdown_link_scan_is_linear():
    """A page is scanned by unauthenticated GETs, so no input may be quadratic."""
    for text in ("[" * 100_000, "[a](" * 40_000, "[x [a][a] " * 20_000, "[a](b(" * 40_000, "[a](<" * 40_000):
        start = time.process_time()
        extract_wikilinks(text)
        assert time.process_time() - start < 3, text[:12]


def test_retarget_refuses_a_name_that_would_not_parse_as_a_link():
    """`[[C#.md]]` parses as a link to `C` with the heading `.md` -- it
    reads fine and points somewhere else. There is no way to write this
    link correctly, so this refuses loudly instead of emitting one."""
    with pytest.raises(ValueError, match="would not parse"):
        markup.retarget_wikilinks(
            "[[Old]]",
            old_path="Old.md",
            new_path="C#.md",
            path_index=_index("Old.md"),
        )


def test_retarget_keeps_a_leading_bom():
    """A BOM survives `read_text(encoding="utf-8")` into page content, and
    dropping it here would silently rewrite the file's first byte as a side
    effect of a link edit."""
    out, n = markup.retarget_wikilinks(
        "﻿---\ntitle: x\n---\n[[Old]]\n",
        old_path="Old.md",
        new_path="New.md",
        path_index=_index("Old.md"),
    )

    assert out == "﻿---\ntitle: x\n---\n[[New]]\n"
    assert n == 1


def test_retarget_of_a_page_with_no_matching_links_changes_nothing():
    content = "No links here at all.\n"
    assert markup.retarget_wikilinks(
        content,
        old_path="Old.md",
        new_path="New.md",
        path_index=_index("Old.md"),
    ) == (content, 0)


# --- indented (4-space) code blocks are code, not content -----------------


def _renders_as_code(content: str) -> bool:
    """Whether the REAL renderer puts `content` in a `<pre><code>` block.

    Every test below asserts its own premise through this rather than
    trusting a hand-written expectation: the whole point of the masking is
    that the extractors agree with the renderer, so the renderer is the
    only thing entitled to say which side of the line a case falls on.

    Imported inside the function, matching this file's existing use of
    `render.py` -- markup.py is the lower layer and does not import it.
    """
    from moziwiki.render import render_page_html  # noqa: PLC0415

    return "<pre><code>" in render_page_html(content, ["Target.md"])


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("after a paragraph", "para\n\n    [[Target]]\n"),
        ("at the very start of the page", "    [[Target]]\n"),
        ("tab-indented", "para\n\n\t[[Target]]\n"),
        ("several lines", "para\n\n    a [[Target]]\n    b\n"),
        ("after a heading", "# H\n\n    [[Target]]\n"),
        ("after a list has ended", "- item\n\ntext\n\n    [[Target]]\n"),
        ("after a blockquote", "> quote\n\n    [[Target]]\n"),
        ("after a fenced block", "```\nx\n```\n\n    [[Target]]\n"),
    ],
)
def test_a_link_in_an_indented_code_block_is_not_a_link(name: str, content: str):
    """The renderer puts these in `<pre><code>`; the extractors used to
    count them as real links anyway, so they reached `PageRead.links`,
    `get_backlinks()` and the wiki-wide graph as phantom missing pages --
    the same class of bug fenced blocks and code spans were already fixed
    for, on the one kind of page that most needs it: a page documenting
    this wiki's own syntax."""
    assert markup.extract_wikilinks(content) == [], name
    assert _renders_as_code(content), "premise: the renderer says code"


@pytest.mark.parametrize(
    ("name", "content"),
    [
        # indented code cannot interrupt a paragraph -- this is a lazy
        # continuation of the line above, and the renderer links it
        ("lazy paragraph continuation", "para\n    [[Target]]\n"),
        # three spaces is not enough to be code
        ("only three spaces", "para\n\n   [[Target]]\n"),
        # inside a list, indentation is list content far more often than code
        ("loose list continuation", "- item\n\n    [[Target]]\n"),
        ("tight list continuation", "- item\n    [[Target]]\n"),
        ("ordered list continuation", "1. item\n\n    [[Target]]\n"),
        ("nested list continuation", "- a\n  - b\n\n    [[Target]]\n"),
    ],
)
def test_indented_text_that_is_not_code_still_yields_its_links(name: str, content: str):
    """The failure direction that matters. Masking too much silently DROPS
    a real, rendered link from the graph and from backlinks, with nothing
    to notice it -- strictly worse than the phantom above, which at least
    shows up as a visible red link. Every case here renders as a live link
    and must be reported as one."""
    assert [link.target for link in markup.extract_wikilinks(content)] == ["Target"], name
    assert not _renders_as_code(content), "premise: the renderer says this is not code"


def test_indented_code_masking_still_preserves_length():
    """Every masking step in this module returns the same length, so
    offsets computed against a masked copy stay valid against the real
    text -- `_scan_real_content()` depends on it."""
    for content in (
        "para\n\n    code\n",
        "\t[[tab]]\n",
        "- item\n\n    not code\n",
        "    a\n    b\n\ntext\n\n    c\n",
    ):
        assert len(markup._mask_code(content)) == len(content), repr(content)


def test_indented_code_inside_a_blockquote_is_code_including_callouts_and_nesting():
    """A blockquote's content is a document in its own right (CommonMark),
    so the same rules recurse one level down -- and a callout is a
    blockquote as far as this is concerned."""
    for content in (
        "> para\n>\n>     [[Target]]\n",
        "> [!note]\n>\n>     [[Target]]\n",
        "> > para\n> >\n> >     [[Target]]\n",
        ">\n>     [[Target]]\n",
        "> [!note]\n> ```\n> [[Target]]\n> ```\n",
    ):
        assert _renders_as_code(content), "premise: the renderer says code"
        assert markup.extract_wikilinks(content) == [], repr(content)


@pytest.mark.parametrize(
    "content",
    [
        "> see [[Target]]\n",
        "> para\n>     [[Target]]\n",  # lazy continuation inside the quote
        "> - item\n>\n>     [[Target]]\n",  # list continuation inside the quote
        "> para\n>\n>   [[Target]]\n",  # only three spaces
    ],
)
def test_quoted_text_that_is_not_code_still_yields_its_links(content: str):
    """The recursion must not become a way to mask MORE than the outer pass
    would: every conservative rule applies unchanged one level down."""
    assert not _renders_as_code(content), "premise: the renderer says this is not code"
    assert [link.target for link in markup.extract_wikilinks(content)] == ["Target"]


def test_indented_code_inside_a_list_item_is_read_as_code():
    """The case this file pinned as a KNOWN BUG until 2026-08-25.

    Eight spaces under `- item` is real indented code to the renderer, and
    the extractors used to report a phantom link there -- reaching
    `PageRead.links`, `get_backlinks()` and the graph as a red node for a
    page nobody ever linked.

    What kept it open was the shape of the fix, not the frequency: closing
    it needs each list item's own content indent, and getting that wrong
    misreads item CONTENT as code, which deletes a real rendered link with
    no symptom at all. The fix takes that constraint as its design rather
    than working around it -- every choice in `_mask_indented_code_blocks`
    rounds the content indent UP (deepest item seen, never reduced; list
    held open as long as possible; tabs suspend masking), and a larger
    content indent can only mask less. See the property test below, which
    is what actually holds the line."""
    content = "- item\n\n        [[Target]]\n"

    assert _renders_as_code(content), "premise: the renderer says code"
    assert markup.extract_wikilinks(content) == []


def test_content_indented_less_than_four_past_the_marker_is_still_content():
    """The other side of the same line, and the one that must never break.
    `- item` puts content at column 2, so the code threshold is 6 and five
    spaces is still content -- measured against the renderer, not assumed
    (a first draft of this test guessed six and was wrong)."""
    content = "- item\n\n     [[Target]]\n"

    assert not _renders_as_code(content), "premise: the renderer says content"
    assert [link.target for link in markup.extract_wikilinks(content)] == ["Target"]


def test_a_nested_item_raises_the_bar_for_calling_something_code():
    """Content indent is the DEEPEST open item's, so eight spaces under a
    twice-nested item is still content. Tracking only the outer item would
    put the bar at 6 and silently swallow this link."""
    content = "- a\n\n  - b\n\n    - c\n\n        [[Target]]\n"

    assert not _renders_as_code(content), "premise: the renderer says content"
    assert [link.target for link in markup.extract_wikilinks(content)] == ["Target"]


def test_a_tab_in_a_list_marker_suspends_masking_rather_than_guessing():
    """CommonMark expands tabs to four-column stops, so a marker's width
    depends on where its tab lands. Rather than reimplement that, masking
    stops for the rest of the list -- which leaves a phantom rather than
    risking a deleted link."""
    content = "-\titem\n\n        [[Target]]\n"

    assert [link.target for link in markup.extract_wikilinks(content)] == ["Target"]


def test_a_leading_tab_at_document_level_is_code_not_a_suspended_list():
    """The distinction a comment got wrong before this test existed. A tab
    AFTER a marker suspends masking (its width is column-dependent), but a tab
    BEFORE one at document level means there is no marker at all -- CommonMark
    reads the line as indented code. Treating it as an unreadable list item
    would stop masking a block that masks correctly."""
    content = "paragraph\n\n\t[[Target]]\n"

    assert _renders_as_code(content), "premise: the renderer says code"
    assert markup.extract_wikilinks(content) == []

    with_marker = "paragraph\n\n\t- [[Target]]\n"
    assert _renders_as_code(with_marker), "premise: still code, marker or not"
    assert markup.extract_wikilinks(with_marker) == []


def test_top_level_indented_code_that_looks_like_a_marker_is_still_code():
    """A nested marker is only believed once a list is already open. At
    document level `    - x` IS indented code, and reading it as a list item
    would stop masking a block that was masked correctly before this change."""
    content = "paragraph\n\n    - looks like a marker\n    [[Target]]\n"

    assert _renders_as_code(content), "premise: the renderer says code"
    assert markup.extract_wikilinks(content) == []


def test_masking_a_list_item_code_block_also_protects_it_from_a_page_move():
    """The harm this masking exists to prevent, on the path where it costs
    something to get wrong. `retarget_wikilinks()` rewrites links when a page
    moves, and before this it would edit the EXAMPLE inside an indented block
    -- silently changing what a page documenting this wiki's own syntax says.
    Extraction and rewriting share `_mask_code()`, and this pins that they
    stay shared."""
    content = "- item\n\n        [[Target]]\n\noutside [[Target]]\n"
    index = markup.build_target_index(["Target.md", "New.md"])

    rewritten, count = markup.retarget_wikilinks(content, old_path="Target.md", new_path="New.md", path_index=index)

    assert count == 1, "only the real link outside the code block"
    assert "        [[Target]]" in rewritten, "the example inside the block is untouched"
    assert "outside [[New]]" in rewritten


def test_a_tag_inside_a_list_item_code_block_is_not_a_tag():
    """`extract_tags()` runs through the same masking, so the fix has to reach
    it too -- a `#tag` in a code example was landing in the tag index."""
    content = "- item\n\n        #incode\n\noutside #outside\n"

    assert markup.extract_tags(content) == {"outside"}


@pytest.mark.parametrize(
    ("name", "content", "expect_masked"),
    [
        ("blockquote list, code", "> - item\n>\n>         [[Target]]\n", True),
        ("blockquote list, content", "> - item\n>\n>      [[Target]]\n", False),
        ("callout list, code", "> [!note] Title\n> - item\n>\n>         [[Target]]\n", True),
        ("fence inside a list", "- item\n\n  ```\n  [[Target]]\n  ```\n", True),
        ("top-level code after the list ends", "- item\n\nparagraph\n\n    [[Target]]\n", True),
    ],
)
def test_list_indent_tracking_survives_the_containers_around_it(name: str, content: str, expect_masked: bool):
    """The list rule is applied inside the blockquote recursion too, and a
    callout is just a blockquote here. Each case asserts the renderer's own
    verdict first, so the expectation cannot drift away from it."""
    assert _renders_as_code(content) is expect_masked, f"premise: {name}"
    assert (markup.extract_wikilinks(content) == []) is expect_masked, name


_LIST_SHAPES = (
    [
        f"{marker}{' ' * gap}item\n\n{' ' * indent}[[Target]]\n"
        for marker in ("-", "*", "1.", "10.")
        for gap in (1, 2, 5)
        for indent in range(0, 13)
    ]
    + [f"- a\n\n{' ' * inner}- b\n\n{' ' * indent}[[Target]]\n" for inner in (2, 4) for indent in range(0, 15)]
    # A SUBLIST on its parent's own marker line, and a QUOTE on one --
    # round 51. The generator above builds its shapes from markers, gaps
    # and indents alone, so it contained neither, and the invariant this
    # list feeds did not hold for either: `_list_content_indent()` read
    # only the FIRST marker on a line, and `_mask_quoted_run()` began every
    # run with "a blank line came before me". Both DELETED a link the
    # renderer draws, which is the one direction the test below forbids.
    + [
        f"{outer} {inner} item\n\n{' ' * indent}[[Target]]\n"
        for outer in ("-", "1.")
        for inner in ("-", "*", "1.")
        for indent in range(0, 13)
    ]
    + [
        f"{marker} >quote\n{' ' * lead}>{' ' * gap}[[Target]]\n"
        for marker in ("-", "1.")
        for lead in (0, 2, 3)
        for gap in (1, 5)
    ]
    + [f">quote\nlazy\n>{' ' * gap}[[Target]]\n" for gap in (1, 5)]
)


@pytest.mark.parametrize("content", _LIST_SHAPES)
def test_a_link_the_renderer_shows_is_never_dropped_by_list_masking(content: str):
    """The safety property, asserted one-directionally on purpose.

    The masking rule is allowed to be conservative -- leaving a phantom is
    the failure this whole change is narrowing, and one left behind is
    visible as a red link. What it must NEVER do is the opposite: mask a
    line the renderer shows, which removes a real link from
    `PageRead.links`/`get_backlinks()`/the graph with nothing to notice.

    So this asserts only that direction, across the shapes that decide it:
    marker kinds, gap widths past the marker, and one level of nesting. The
    renderer is the oracle, since agreeing with it is the only thing the
    masking is for."""
    if _renders_as_code(content):
        return
    assert [link.target for link in markup.extract_wikilinks(content)] == ["Target"], content


def test_two_spellings_of_one_attachment_name_are_refused_not_picked_between():
    """D4 says an ambiguous attachment must be refused, because a wrongly
    picked image is silently the wrong image -- no red link, nothing for
    `check_links` to say. The exact-full-path rung of the ladder was skipping
    that: an NFC and an NFD spelling of one name are two different files on a
    composition-preserving filesystem (ext4, the deployment target), both
    match the key exactly, and the first one was returned.

    Reached through a SPELLING rather than through two folders, which is why
    the two-folder tests above never caught it."""
    nfc = "café.png"
    nfd = unicodedata.normalize("NFD", nfc)
    assert nfc != nfd
    index = markup.build_target_index([nfc, nfd])

    assert markup.resolve_asset_path("café.png", index) is None


def test_qualifying_the_path_does_not_rescue_a_two_spellings_collision():
    """The remedy the MCP instructions used to give for an ambiguous
    attachment -- "qualify it" -- works for two folders and does nothing here,
    because both files answer to the qualified name too. An agent following
    that advice would loop. The instructions now say so, and this pins why."""
    nfc = "design/logó.png"
    nfd = unicodedata.normalize("NFD", nfc)
    index = markup.build_target_index([nfc, nfd])

    assert markup.resolve_asset_path("logó.png", index) is None, "bare name: ambiguous"
    assert markup.resolve_asset_path("design/logó.png", index) is None, "qualified: still ambiguous"


def test_a_single_exact_attachment_match_still_wins_over_a_suffix_match():
    """The rung itself still works: one exact match beats a deeper path that
    merely ends the same way."""
    index = markup.build_target_index(["a/x.png", "b/a/x.png"])

    assert markup.resolve_asset_path("a/x.png", index) == "a/x.png"


# --- attachments are not pages --------------------------------------------


@pytest.mark.parametrize("ext", [".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".PNG"])
def test_an_image_embed_is_an_asset_not_a_page_link(ext: str):
    """`![[diagram.png]]` is how an Obsidian vault embeds an attachment,
    and `render.py` turns it into an `<img>`. The extractors normalized the
    target to `diagram.png.md` and reported it as a link to a missing page,
    so every image in the wiki read as a broken link."""
    (link,) = markup.extract_wikilinks(f"![[diagram{ext}]]\n")
    assert markup.is_asset_embed(link) is True


def test_a_plain_wikilink_to_an_image_name_is_still_a_page_link():
    """Scoped to EMBEDS, mirroring render.py exactly: only `![[...]]`
    checks the extension there, so `[[diagram.png]]` really does link to a
    page named `diagram.png.md`. Treating it as an asset here would
    disagree with what the reader is shown."""
    (link,) = markup.extract_wikilinks("[[diagram.png]]\n")
    assert markup.is_asset_embed(link) is False


def test_a_note_embed_is_not_an_asset():
    """`![[Page]]` is transclusion -- a real reference to a real page, and
    the thing `is_asset_embed` must not swallow."""
    for content in ("![[Overview]]\n", "![[Overview.md]]\n", "![[Overview#Heading]]\n"):
        (link,) = markup.extract_wikilinks(content)
        assert markup.is_asset_embed(link) is False, content


def test_resolve_asset_path_walks_the_whole_ladder():
    """Direct unit tests for the ladder, because the RENDERER cannot test it.

    `_asset_src()` falls back to the literal target when resolution returns
    None, and for a fully-qualified target that fallback string is byte-
    identical to the resolved one -- so a render-level assertion on `src`
    passes whether the exact-match rung fired or the whole lookup failed.
    Deleting that rung left the full suite green while `unresolved_assets()`
    started reporting perfectly good full-path embeds as broken. This is the
    test that dies for it."""
    index = markup.build_target_index(["notes/logo.png", "deep/notes/logo.png", "attachments/solo.png"])

    # An exact full path beats a suffix match: `notes/logo.png` NAMES the
    # first and merely ends the second.
    assert markup.resolve_asset_path("notes/logo.png", index) == "notes/logo.png"
    assert markup.resolve_asset_path("deep/notes/logo.png", index) == "deep/notes/logo.png"

    # A unique suffix resolves -- the ordinary `![[solo.png]]` case.
    assert markup.resolve_asset_path("solo.png", index) == "attachments/solo.png"

    # Ambiguous resolves to NOTHING rather than to `min()` (SPEC §4.10 D4).
    assert markup.resolve_asset_path("logo.png", index) is None

    assert markup.resolve_asset_path("missing.png", index) is None
    assert markup.resolve_asset_path("", index) is None


def test_resolve_asset_path_compares_under_nfc_but_returns_the_on_disk_path():
    """The composition fix, at the unit level: a target typed in one Unicode
    composition must find a file saved in another, and must then hand back
    the filesystem's own spelling -- returning the normalized form would
    point at a name that does not exist on a composition-sensitive
    filesystem."""
    on_disk = unicodedata.normalize("NFD", "café.png")
    typed = unicodedata.normalize("NFC", "café.png")
    assert on_disk != typed  # sanity

    index = markup.build_target_index([on_disk])

    assert markup.resolve_asset_path(typed, index) == on_disk


def test_pdf_video_and_audio_embeds_are_attachments_now():
    """This test used to assert the opposite, and the reason it flipped is
    recorded in the version that did: `![[report.pdf]]` reading as a missing
    PAGE was correct only while the renderer showed it as a missing note, and
    "if the renderer ever learns to embed PDFs, this test is where that has
    to be reconsidered". SPEC §4.10 D5 is that day. The two must move in the
    same commit or the wiki either demands a `report.pdf.md` nobody should
    write, or renders a player for a file `check_links` calls a broken page."""
    for content in ("![[report.pdf]]\n", "![[clip.mp4]]\n", "![[talk.mp3]]\n", "![[song.FLAC]]\n"):
        (link,) = markup.extract_wikilinks(content)
        assert markup.is_asset_embed(link) is True, content


def test_a_format_this_app_cannot_show_is_still_not_an_attachment():
    """The set is what the renderer can DISPLAY, not "anything with a dot in
    it" -- a `.zip` has no element to render into, so it stays a page target
    and `/assets/*` keeps 404ing it (SPEC §4.10 D5).

    `.xlsx` used to be in this list and moved out on 2026-08-26, which is the
    decision D5's amendment records rather than a loosening of the rule the
    rest of this test states: `moziwiki/office.py` reads an `.xlsx` and a
    template renders it, so the app CAN show one. `.xls`/`.doc` stay here for
    exactly the reason `.zip` does -- nothing in this app can read the
    pre-OOXML container, so serving one would be a download endpoint, which is
    a different decision (SPEC §4.10 ④)."""
    for content in ("![[archive.zip]]\n", "![[data.csv]]\n", "![[legacy.xls]]\n", "![[legacy.doc]]\n"):
        (link,) = markup.extract_wikilinks(content)
        assert markup.is_asset_embed(link) is False, content


def test_office_attachments_are_attachments_now():
    """The other half of the move above, and the reason the two must land in
    one commit: `is_asset_embed()` deciding an `.xlsx` embed is a page
    reference while the renderer draws an attachment link for it is exactly
    the drift §4.8 closed for images and §4.10 D5 closed for PDFs -- the wiki
    would demand a `report.xlsx.md` nobody should write, on a page that is
    already showing the file."""
    for content in ("![[report.xlsx]]\n", "![[design.docx]]\n", "![[REPORT.XLSX]]\n"):
        (link,) = markup.extract_wikilinks(content)
        assert markup.is_asset_embed(link) is True, content


def test_the_extension_lists_are_the_same_objects_all_three_modules_use():
    """The whole point of keeping these constants in markup.py: three modules
    have to agree, and previously only the renderer and the asset route did.
    A second copy is how they drift -- which now matters more than it did,
    because the sets are split by KIND and a `.mp4` in the renderer's video
    list but not the route's allowlist renders a player pointed at a 404."""
    from moziwiki.render import EMBEDDABLE_EXTENSIONS as RENDER_EMBEDDABLE  # noqa: PLC0415
    from moziwiki.render import IMAGE_EXTENSIONS as RENDER_IMAGES  # noqa: PLC0415
    from moziwiki.render import OFFICE_EXTENSIONS as RENDER_OFFICE  # noqa: PLC0415
    from moziwiki.routers.assets import _ALLOWED_EXTENSIONS  # noqa: PLC0415

    assert RENDER_IMAGES is markup.IMAGE_EXTENSIONS
    assert RENDER_EMBEDDABLE is markup.EMBEDDABLE_EXTENSIONS
    assert RENDER_OFFICE is markup.OFFICE_EXTENSIONS
    assert _ALLOWED_EXTENSIONS == frozenset(markup.EMBEDDABLE_EXTENSIONS)

    # Every kind reachable from the union, and no kind reachable twice --
    # `_asset_embed_element()` dispatches by first match, so an extension in
    # two kind lists would silently pick whichever is tested first. The Office
    # kind joined on 2026-08-26; the partition assertion below is what made
    # adding it a one-line change rather than a search for every list that
    # needed to hear about it.
    kinds = (
        markup.IMAGE_EXTENSIONS,
        markup.PDF_EXTENSIONS,
        markup.VIDEO_EXTENSIONS,
        markup.AUDIO_EXTENSIONS,
        markup.OFFICE_EXTENSIONS,
    )
    flat = [ext for kind in kinds for ext in kind]
    assert sorted(flat) == sorted(markup.EMBEDDABLE_EXTENSIONS)
    assert len(flat) == len(set(flat)), "an extension must belong to exactly one kind"


# -- round 47: the masking pair's own limits ------------------------------


def test_split_frontmatter_returns_no_frontmatter_for_a_recursion_bomb():
    """PyYAML's composer is recursive descent, so deeply nested flow
    collections raise the BUILTIN `RecursionError` -- not a `yaml.YAMLError`
    subclass, so it escaped the handler entirely and propagated out of
    `extract_tags()`/`extract_aliases()`.

    Those run over EVERY page on every backlinks/graph/tag request, so one
    such file -- and a vault is a real directory, so it can arrive by git
    pull without passing through this app -- turned `GET /graph` and every
    `/wiki/*` view into a 500 for the whole wiki. A frame limit is not a
    parse error in Python's type hierarchy, but it is one here: the block
    does not parse as a mapping, and the documented answer to that is
    `({}, content)` unchanged.
    """
    content = "---\na: " + "[" * 600 + "\n---\nbody\n"
    assert markup.split_frontmatter(content) == ({}, content)
    # ...and the callers that actually feed on it stay up.
    assert extract_tags(content) == set()
    assert extract_wikilinks(content) == []


def test_a_deeply_nested_blockquote_does_not_exhaust_the_stack():
    """`_mask_quoted_run()` and `_mask_indented_code_blocks()` call each
    other once per `>` level. Nothing bounded that, so ~497 markers on ONE
    line raised RecursionError out of `extract_wikilinks()` -- from a
    600-byte file, against a renderer that handles the same input
    iteratively and fine. No test in this file or test_render.py nested
    deeper than three levels.
    """
    content = ">" * 600 + " hi [[Target]]\n"
    assert [link.target for link in extract_wikilinks(content)] == ["Target"]
    assert _rendered_link_targets(content, ["Target.md"]) == ["/wiki/Target"]


def test_a_blockquote_inside_a_list_does_not_delete_the_next_indented_line():
    """The blockquote branch used to reset `list_indent`/`prev_blank` after
    recursing, and both failed in the UNSAFE direction
    `_mask_indented_code_blocks()`'s docstring swears it never takes: a
    quote nested in a list item does not end the list, so throwing the
    item's content indent away masked ordinary list content -- still
    rendered, still live -- as an indented code block.

    `test_a_link_the_renderer_shows_is_never_dropped_by_list_masking`
    asserts exactly this property but builds its shapes from
    markers/gaps/indents alone, so no shape contains a blockquote.
    """
    content = "- item one\n  > quoted\n\n    [[Real Page]] still item content\n"
    assert _rendered_link_targets(content, ["Real Page.md"]) == ["/wiki/Real%20Page"]
    assert [link.target for link in extract_wikilinks(content)] == ["Real Page"]
    # The same masking feeds tags and (via retarget_wikilinks) page moves.
    assert extract_tags("- item one\n  > quoted\n\n    text #realtag here\n") == {"realtag"}


def test_masking_code_spans_is_not_quadratic_in_the_number_of_spans():
    """`_mask_code_spans()` re-ran `_WIKILINK_RE.search(segment, pos)` on
    every iteration, so a block with many code spans and no wikilink
    re-scanned the whole remaining segment once per span before failing
    every time: 59s for one 80KB paragraph, on the code path every `/graph`
    and every backlinks render walks for every page.

    This is the shape `_SCAN_RE`'s own comment says it exists to prevent,
    reintroduced one layer down -- and round 45's code-span pass was the
    only masking rule this file never gave a quadratic guard.
    """
    content = "`a` " * 20000
    start = time.process_time()
    assert extract_tags(content) == set()
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like the O(n^2) blowup regressed"

    # Caching the two matches must not change WHICH rule wins: mistune's
    # inline scan is leftmost-match, so a wikilink that starts before a
    # code span consumes it (round 45), and a code span that starts first
    # still blanks the link inside it.
    assert extract_wikilinks("[[Page#a `b` c]]")[0].heading == "a `b` c"
    assert [link.target for link in extract_wikilinks("`[[Fake]]` and [[Real]]")] == ["Real"]


def test_rendered_asset_urls_decode_a_percent_encoded_prefix_exactly_once():
    """The already-decoded candidate had its remainder decoded a SECOND time,
    one decode more than the ASGI server performs on `scope["path"]`.

    An attachment whose filename contains a percent-escape-shaped substring
    -- `report%20final.png`, what saving a file from a URL produces -- came
    back as `report final.png`, a name nothing in the vault has. The two
    spellings of one URL then disagreed, and `orphaned_assets()` named the
    actively-displayed file as safe to delete. Attachments have no version
    history (docs/SPEC.md §4.10 D10), so that direction is unrecoverable.
    """
    encoded_prefix = markup.extract_rendered_asset_urls('<img src="/assets%2Freport%2520final.png">', "p.md")
    plain_prefix = markup.extract_rendered_asset_urls('<img src="/assets/report%2520final.png">', "p.md")
    assert encoded_prefix == {"report%20final.png"}
    assert encoded_prefix == plain_prefix, "the same file, spelled two ways, must resolve to one name"

    # The encoded-separator case the second candidate exists for still works,
    # and an ordinary escaped space still decodes (once).
    assert markup.extract_rendered_asset_urls('<img src="/assets%2Fa%2Fx.png">', "p.md") == {"a/x.png"}
    assert markup.extract_rendered_asset_urls('<img src="/assets/a%20b.png">', "p.md") == {"a b.png"}


# -- regression tests for confirmed round-47 audit findings that the fix
# rounds missed: six ways the extractors disagreed with the renderer about
# block structure, escapes, footnote definitions and YAML-typed
# frontmatter. Each one is asserted against `render_page_html()` as the
# oracle, which is the invariant this whole module exists to keep.


def test_a_tab_indented_block_marker_is_not_a_block_marker():
    """`_BLOCKQUOTE_RE`/`_ATX_HEADING_RE`/`_LIST_START_RE` accepted a leading
    TAB; mistune's real block rules accept only spaces.

    A tab advances to the next four-column stop, so a tab-indented line is
    never a block marker in CommonMark -- it is indented code, or a lazy
    paragraph continuation. Believing otherwise failed in both directions:
    a `[[Link]]` in a tab-indented code EXAMPLE leaked out as a phantom
    edge (the blockquote path skipped the indented-code mask), and a
    tab-indented middle line tore a chunk in half around ordinary
    paragraph text, dropping a real, rendered multi-line wikilink.
    """
    phantom = "para\n\n\t> [[Target]]\n"
    assert _rendered_link_targets(phantom, ["Target.md"]) == [], "the renderer shows this as <pre><code>"
    assert extract_wikilinks(phantom) == []

    # The mirror direction: each of these renders ONE real link spanning
    # all three lines, so none of the three shapes may split the chunk.
    for middle in ("\t# not a heading", "\t- not a list", "\t> not a quote"):
        content = f"open [[Real\n{middle}\nPage]] link\n"
        assert _rendered_link_targets(content, ["Real.md"]), middle
        assert extract_wikilinks(content), middle


def test_an_over_indented_line_does_not_close_a_fence():
    """`_FENCE_CLOSE_RE` allowed unlimited leading whitespace; CommonMark
    §4.5 (and `BlockParser.parse_fenced_code`) allow at most three spaces.

    A four-space-indented backtick run is code CONTENT, so this fence never
    closes there. Ending the mask on it left a `[[Link]]` in a nested-fence
    example scanned as live markdown -- the phantom-missing-page failure on
    a page documenting this wiki's own syntax that `_mask_code()` exists to
    prevent.

    The fixture below gained a real closer and a second link in round 56,
    and had to: an unclosed fence now puts its body BACK, so the old
    fixture (`"```\\ncode line\\n    ```\\n[[Real Page]] here\\n"`) reports
    that link with the anchor correct AND with it loosened to `^[ \\t]*`, and
    pins nothing. Measured on the shape below instead -- correct anchor
    `["Real Page"]`; `^[ \\t]*` `["Phantom", "Real Page"]` with the round-56
    rollback and `["Phantom"]` without it, so it discriminates in both
    worlds. Flipping the old expectation to match the new behaviour was the
    obvious move and the wrong one: it lets the mutation through.
    """
    content = "```\ncode line\n    ```\n[[Phantom]] here\n```\n[[Real Page]] after\n"
    assert _rendered_link_targets(content, ["Real Page.md", "Phantom.md"]) == ["/wiki/Real%20Page"]
    assert [link.target for link in extract_wikilinks(content)] == ["Real Page"]

    # A closer indented three spaces is still a closer, so the link after
    # it is real -- the fix must not swallow the rest of the document.
    closed = "```\ncode line\n   ```\n[[Real Page]] here\n"
    assert _rendered_link_targets(closed, ["Real Page.md"]) == ["/wiki/Real%20Page"]
    assert [link.target for link in extract_wikilinks(closed)] == ["Real Page"]


def test_crlf_content_keeps_its_block_boundaries():
    """Every line pattern here is `$`-anchored over `[ \\t]`, so on CRLF
    content a blank line arrives as `"\\r"` and matches none of them.

    `_split_into_scan_chunks()` then returned one chunk spanning paragraphs
    mistune keeps separate: a `%%...%%` comment appeared to close across a
    blank line and HID a real, rendered link, and a `[[` in one paragraph
    paired with a `]]` in the next and fabricated one. CRLF reaches these
    extractors from any Windows client writing through the JSON API, which
    `schemas.py` deliberately admits.
    """
    hidden = "%%note\r\n\r\nSee [[Real Page]] and %%\r\n"
    assert _rendered_link_targets(hidden, ["Real Page.md"]) == ["/wiki/Real%20Page"]
    assert [link.target for link in extract_wikilinks(hidden)] == ["Real Page"]
    assert extract_wikilinks(hidden) == extract_wikilinks(hidden.replace("\r", ""))

    phantom = "open bracket [[before\r\n\r\nafter]] and #tag\r\n"
    assert _rendered_link_targets(phantom, []) == []
    assert extract_wikilinks(phantom) == []
    assert extract_tags(phantom) == {"tag"}


def test_a_callout_marker_after_a_lazy_continuation_is_ordinary_paragraph_text():
    """A non-blank, non-`>` line after a blockquote is a lazy continuation:
    the quote stays OPEN, so the next `> [!type]` line is not a fresh
    callout at all.

    `_split_into_scan_chunks()` reset its blockquote depth on that line, so
    the marker+title line looked one level deeper than nothing and was
    excluded from every chunk as an inert callout title -- while mistune
    renders it as paragraph text with the `[!type]` literal and its link
    and tag LIVE.
    """
    content = "> quote\npara\n> [!note] [[Theta]] #theta\n"
    assert _rendered_link_targets(content, ["Theta.md"]) == ["/wiki/Theta"]
    assert [link.target for link in extract_wikilinks(content)] == ["Theta"]
    assert extract_tags(content) == {"theta"}

    # A callout that really IS fresh still has an inert title: the title is
    # never inline-parsed (callout.py escapes it), so excluding it stays
    # right in exactly the cases round 37/39/40 established.
    for fresh in ("> [!note] #mu [[Theta]]\n", "para\n> [!note] #mu [[Theta]]\n", "> > [!note] #mu [[Theta]]\n"):
        assert _rendered_link_targets(fresh, ["Theta.md"]) == [], fresh
        assert extract_wikilinks(fresh) == [], fresh
        assert extract_tags(fresh) == set(), fresh


def test_a_tag_hidden_in_a_comment_inside_a_footnote_definition_stays_hidden():
    """`extract_tags()` resolved comments against the footnote-MASKED copy
    but re-scanned the copy that still has the definition's text.

    Inside a definition every character is a space in the first view, so no
    `%%...%%` (or math span) is ever recognized there -- and the sweep then
    read a `#tag` straight out of a comment the renderer deletes, listing
    the page under a tag no reader can find on it.
    """
    from moziwiki.render import render_page_html

    for content in ("ref[^1]\n\n[^1]: note %% #hiddentag %% end\n", "ref[^1]\n\n[^1]: note $x #hiddentag$ here\n"):
        assert 'class="wikitag"' not in render_page_html(content, []), content
        assert extract_tags(content) == set(), content

    # The other direction is what makes the footnote mask itself unusable
    # here: a definition's own text IS rendered, live, in the footnotes
    # section, so a plain tag in one must still be found.
    plain = "Body text.[^1]\n\n[^1]: #realtag in the footnote body.\n"
    assert 'class="wikitag"' in render_page_html(plain, [])
    assert extract_tags(plain) == {"realtag"}


def _renderer_link_and_tag_targets(content: str, known: list[str]) -> tuple[list[str], list[str]]:
    """Every page-to-page wikilink and every tag `render.py` really draws."""
    import re as _re

    from moziwiki.render import render_page_html

    html = render_page_html(content, known)
    links = [h for h in _re.findall(r'<a class="wikilink[^"]*" href="([^"]*)"', html) if not h.startswith("#")]
    return links, _re.findall(r'<a class="wikitag" href="/tags/([^"]*)"', html)


_KNOWN = ["Note.md", "Alpha.md", "Beta.md", "Gamma.md"]

#: Shapes where the RENDERER escapes the markup and the extractors must be
#: silent about it -- round 51. Every one of them reported a link or a tag
#: (a `/graph` edge nobody wrote, a `/check-links` "missing page" invented
#: out of escaped text, and `retarget_wikilinks()` editing text the reader
#: can SEE) or, in the first group, blanked one the renderer draws.
_ESCAPED_BLOCKS = [
    # A whole-line `![[...]]` left mistune an OPEN paragraph, so a type-7
    # opener on the next line could not interrupt it while `_mask_chunk()`
    # read it as a block head. Fixed in `render._parse_embed_block`.
    "![[Note]]\n<span>\nSee [[Alpha]] and #realtag\n",
    "![[Note]]\n</pre>\nSee [[Alpha]] and #realtag\n",
    "![[Note]]\n<my-tag>\nSee [[Alpha]] and #realtag\n",
    # The chunk boundary at that same line cut an OPEN raw-HTML block in
    # two, so the chunk no longer began with the opener.
    "<div>\nx\n![[Note]]\n[[Alpha]] #realtag\n",
    "</div>\n![[Note]]\n[[Alpha]] #realtag\n",
    "<span>\nx\n![[Note]]\n[[Alpha]] #realtag\n",
    # Every other boundary inside a type-6/type-7 block did the same.
    "<br>\n# See [[Alpha]] and #realtag\n",
    "<br>\n- See [[Alpha]] and #realtag\n",
    "<br>\n> See [[Alpha]] and #realtag\n",
    "<br>\n---\nSee [[Alpha]] and #realtag\n",
    "<span>\n1. See [[Alpha]] and #realtag\n",
    "<v>\n$$x$$\nSee [[Alpha]] and #realtag\n",
    # `_HTML_BLOCK_OPEN_RE` required a delimiter after the tag name that
    # mistune's own rule does not.
    "<div[[Alpha]] #realtag\nmore text\n",
    '<p"[[Alpha]] #realtag\nmore text\n',
]


@pytest.mark.parametrize("content", _ESCAPED_BLOCKS)
def test_no_extractor_reads_a_raw_html_block_the_renderer_escapes(content: str):
    """The renderer is the oracle, asserted first so the expectation cannot
    drift away from it."""
    links, tags = _renderer_link_and_tag_targets(content, _KNOWN)
    assert (links, tags) == ([], []), f"premise: {content!r}"
    assert [link.target for link in extract_wikilinks(content) if link.target != "Note"] == []
    assert extract_tags(content) == set()
    index = markup.build_target_index(["Alpha.md", "New.md"])
    assert markup.retarget_wikilinks(content, old_path="Alpha.md", new_path="New.md", path_index=index)[1] == 0


#: The mirror image: shapes the renderer draws LIVE, which the extractors
#: were blanking. Every one of them is a DELETED link -- missing from
#: `/graph`, backlinks, `/check-links` and `/tags/*`, and silently skipped
#: by `move_page`'s rewrite -- on a page that renders perfectly.
_LIVE_AFTER_A_MASK = [
    # An unclosed fence on a list item's CONTINUATION line. mistune ends the
    # block with the ITEM; this module ran it to end of document.
    "- Example:\n  ```md\n  sample\n\nSee [[Alpha]] and #realtag\n",
    "1. Example:\n   ```md\n   sample\n\nSee [[Alpha]] and #realtag\n",
    "- Example:\n  ```md\n  sample\n- next\n\nSee [[Alpha]] and #realtag\n",
    # A fence-SHAPED line inside a raw HTML block is raw HTML, not a fence.
    "<details>\n```\n</details>\n\nSee [[Alpha]] and #realtag\n",
    "<div>\n```\n</div>\n\nSee [[Alpha]] and #realtag\n",
    "<pre>\n```\n</pre>\n\nSee [[Alpha]] and #realtag\n",
    "<br>\n```\n\nSee [[Alpha]] and #realtag\n",
    # Round 53, the same DELETION direction one level further out: three
    # shapes where this scanner opens a fence nothing ever closes and used
    # to claim the rest of the FILE for it.
    #
    # A list-opened fence, then its own closer, then an odd third run: the
    # suppression ends on the closer and the third run reads as a fresh
    # top-level opener.
    "- ```\n```\n```\nSee [[Alpha]] and #realtag\n",
    # `_LIST_FENCE_RE.sub()` runs BEFORE this scanner and had already
    # blanked the indented closer, so the scanner never saw it.
    "```\n- ```\n ```\nSee [[Alpha]] and #realtag\n",
    # A type-6 HTML opener may interrupt a paragraph; this scanner only
    # believes one at a block start, so it read the raw-HTML ``` as a fence.
    "e\n<div\n```\n\nSee [[Alpha]] and #realtag\n",
]


@pytest.mark.parametrize("content", _LIVE_AFTER_A_MASK)
def test_no_mask_deletes_a_link_or_tag_the_renderer_draws(content: str):
    links, tags = _renderer_link_and_tag_targets(content, _KNOWN)
    assert (links, tags) == (["/wiki/Alpha"], ["realtag"]), f"premise: {content!r}"
    assert [link.target for link in extract_wikilinks(content)] == ["Alpha"]
    assert extract_tags(content) == {"realtag"}


#: Fence SHAPES, generated the way `_LIST_SHAPES` is: the dimensions that
#: decide where `mask_fenced_blocks()` thinks a fenced block ENDS, crossed.
#: Fence character and run length; where the opener sits (on a list-item
#: MARKER, indented inside an open item, at column 0, inside a blockquote);
#: what follows the body (nothing, a closer at the opener's own indent, an
#: over-indented run that is code CONTENT, a dedented column-0 run); one
#: line before the opener (nothing, a raw HTML block, a table, a paragraph,
#: a paragraph a type-6 opener then interrupts); and an odd extra run after
#: the closer. The payload is always the last line.
#:
#: The extra run is the dimension that gives this corpus teeth -- with a
#: single opener/closer pair the scanner and mistune agree everywhere and
#: the whole thing passes with the round-56 rollback removed. Measured: 144
#: of these 520 shapes render the payload live, and 24 of the 144 go red
#: when the rollback is taken back out.
_FENCE_SHAPES = tuple(
    dict.fromkeys(
        lead + opener + body + closer + tail + "See [[Alpha]] and #realtag\n"
        for char in ("`", "~")
        for run in (char * 3, char * 4)
        for opener, body, at_indent in (
            (f"- {run}\n", "  sample\n", f"  {run}\n"),
            (f"- Example:\n  {run}\n", "  sample\n", f"  {run}\n"),
            (f"{run}\n", "sample\n", f"{run}\n"),
            (f"> {run}\n", "> sample\n", f"> {run}\n"),
        )
        for closer in ("", at_indent, f"    {run}\n", f"{run}\n")
        for lead in ("", "<div>\n", "para\n<div\n", "| a | b |\n|---|---|\n", "para\n")
        for tail in ("", f"{run}\n")
    )
)


@pytest.mark.parametrize("content", _FENCE_SHAPES)
def test_a_link_the_renderer_shows_is_never_dropped_by_fence_masking(content: str):
    """The same one-directional safety property `_LIST_SHAPES` asserts, on
    the masking pass that actually broke it.

    The list rule survived its own 742 shapes intact; the fence scanner did
    not survive these. Masking too little leaves a phantom -- a red link
    somebody can see. Masking too much deletes a link from `PageRead.links`,
    `get_backlinks()` and the graph with no symptom at all, and lets
    `move_page(rewrite_links=True)` report success over a link it silently
    skipped. So only that direction is asserted.

    `_renderer_link_and_tag_targets` is the oracle rather than
    `_renders_as_code()`, which every other masking test here uses. That
    helper asks whether the page contains a `<pre><code>` ANYWHERE, and
    every shape below opens a fence, so on this corpus it is true of the
    live payloads too: measured, it skips all 144 of them and would leave
    this test asserting nothing at all."""
    links, tags = _renderer_link_and_tag_targets(content, _KNOWN)
    if (links, tags) != (["/wiki/Alpha"], ["realtag"]):
        return
    assert [link.target for link in markup.extract_wikilinks(content)] == ["Alpha"], content
    assert markup.extract_tags(content) == {"realtag"}, content


#: The near-misses round 51's own fixes had to be narrowed for, kept as
#: their own cases because each one is a guard that produces no symptom
#: when it is wrong -- it deletes MORE, quietly. Found by a 40,000-document
#: differential against `render_page_html()` as oracle, which finished at
#: zero new deletions and 107 fixed.
_SUPPRESSION_NEAR_MISSES = [
    # `_split_into_scan_chunks()` may not stop making boundaries at a chunk
    # head that mistune still has a BLOCKQUOTE open at: the raw-HTML block
    # ends with the quote, not at the blank line. (`# H` one line up
    # satisfies `_opens_a_block()`, which is why that check is not enough
    # on its own.)
    ("``\n# H\n> quote\n# H\n<details>\n- item\n[^1]: #tag\nsee[^1]\n", [], {"tag"}),
    # ... nor at one it has a LIST open at, which is what `_opens_a_block()`
    # does refuse: the excluded `$$x$$` line starts the chunk at `<br>`.
    ("1. >q\n$$x$$\n<br>\n\t- tabbed\n# H\n$$x$$\nSee [[Alpha]] and #realtag\n<!--\n", ["Alpha"], {"realtag"}),
    (
        "![[Note]]\n<pre>\n>\n</pre>\n        deep [[Beta]]\n## H2\n- item\nSee [[Alpha]] and #realtag\n",
        ["Note", "Alpha"],
        {"realtag"},
    ),
    # `mask_fenced_blocks()` asks the CLOSER before the list-item dedent:
    # a closing fence legitimately sits at column 0 under an indented
    # opener, and reading it as a dedent turned it into a fresh opener that
    # ran to end of document.
    ("  - nested\n[a]: /x\n  ```\n```\n[^1]: #tag\nsee[^1]\n  - nested\n", [], {"tag"}),
]


@pytest.mark.parametrize(("content", "links", "tags"), _SUPPRESSION_NEAR_MISSES)
def test_round_51s_own_masking_never_swallowed_more_than_the_block_it_bounds(
    content: str, links: list[str], tags: set[str]
):
    assert [link.target for link in extract_wikilinks(content)] == links, content
    assert extract_tags(content) == tags, content


def test_a_footnote_definition_is_not_a_link_reference_definition():
    """`[^key]:` satisfies `_REF_LINK_OPEN_RE` exactly, and when the body
    also parses as a link destination the whole definition was blanked --
    round 51. mistune registers `ref_footnote` AHEAD of `ref_link`, so the
    line is a footnote whose text renders live in `<section
    class="footnotes">`, and `extract_tags()` is the one caller with no
    footnote mask underneath that pass.

    The last two cases are the control: a definition nobody references
    renders nothing and must stay unfound, and a real link reference
    definition is still masked.
    """
    for content, expected in (
        ('[^1]: https://example.com "the #android guide"\n\nsee[^1]\n', {"android"}),
        ("[^src]: #출처\n\n본문[^src]\n", {"출처"}),
        ("[^1]: #tag\n\nsee[^1]\n", {"tag"}),
        ("[^1]: #unreferenced\n\nno reference here\n", set()),
        ('[a]: /x "the #android guide"\n\n[a]\n', set()),
    ):
        _links, tags = _renderer_link_and_tag_targets(content, [])
        # The href is percent-encoded; the tag itself is what is compared.
        assert {unquote(tag) for tag in tags} == expected, f"premise: {content!r}"
        assert extract_tags(content) == expected, content


def test_extract_tags_does_not_quadratically_blow_up_on_many_link_reference_definitions():
    """A run of CONSECUTIVE definitions has no blank line until the run
    ends, and `_link_reference_definition_end()` searched forward to one
    per definition -- O(n^2) on the hot path of BOTH extractors, which
    `get_backlinks()`/`get_link_graph()` run over every page per request.

    Re-measured for `extract_tags()`, before `_BlankLineCursor` -> after:
    1,000 definitions (16,780 B) 0.330 -> 0.023 s, 2,000 (35,780 B)
    1.520 -> 0.040 s, 4,000 (73,780 B) 6.684 -> 0.084 s. 4,000 is the size
    below because the unbounded version FAILS this ceiling in about seven
    seconds rather than hanging.
    """
    content = "".join(f"[l{i}]: /x{i}.md\n" for i in range(4_000))
    start = time.process_time()
    extract_tags(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


def test_extract_wikilinks_does_not_quadratically_blow_up_on_many_link_reference_definitions():
    content = "".join(f"[l{i}]: /x{i}.md\n" for i in range(4_000))
    start = time.process_time()
    extract_wikilinks(content)
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like a performance regression"


def test_a_two_character_backtick_run_is_neither_a_fence_opener_nor_a_fence_closer():
    """`_FENCE_OPEN_RE` spells the run length `{3,}`, and round 51 measured
    it surviving a mutation to `{2,}` with the full suite green -- nothing
    asserted that a line of exactly two backticks is not a fence opener.

    The failure direction is the one this whole masking rule exists to
    avoid: at `{2,}` an opener blanks every `[[link]]` and `#tag` below it,
    on a page documenting backtick syntax, which is exactly the page class
    `_mask_code()` was added for. The literals below are two and three
    backticks written out, never a slice of the pattern -- a guard derived
    from the constant it pins cannot see that constant loosen.

    `_FENCE_CLOSE_RE`'s own `{3,}` was reported as the same gap and is very
    nearly not one: every site that consults it compares run lengths
    afterwards (`len(closer["fence"]) >= fence_len`) and
    `_nothing_is_open_above()` reaches the same answer for a two-backtick
    line either way, so the closer half below pins the LENGTH COMPARISON,
    which is the thing that actually decides it -- dropping that clause
    makes this test fail.

    Round 53 added the one consultation that does NOT compare lengths
    afterwards -- the unclosed-fence rollback asks `_FENCE_CLOSE_RE` which
    lines to leave blanked -- so this docstring's older "changes NO output"
    is no longer quite true. Re-measured over the same 120,000 documents:
    `{2,}` moves exactly one, `"~~~~\n$$\n``\nSee [[Alpha]] and #realtag\n``\n\tcode\n"`,
    and it moves it in the PHANTOM direction (34,682 -> 34,683 documents
    over-reporting, deletions unchanged at 20). One phantom is not worth a
    guard of its own, and a guard on it would pin the rollback's shape
    rather than the run length; the sentence is corrected instead of being
    left to rot.
    """
    # Opener: `` on its own line is a paragraph, not a fence.
    opener = "``\n\n[[Real Target]] and #realtag\n"
    from moziwiki.render import render_page_html

    assert 'class="wikilink"' in render_page_html(opener, ["Real Target.md"])
    assert [link.target for link in extract_wikilinks(opener)] == ["Real Target"]
    assert extract_tags(opener) == {"realtag"}

    # Closer: a shorter run inside a longer fence does not close it, so both
    # links stay inside one block. Written CLOSED (round 56): an unclosed
    # fence now restores its own body, so the older unclosed fixture reported
    # both links whether or not the length comparison was there, and pinned
    # nothing. Measured on this one -- dropping
    # `and len(closer["fence"]) >= fence_len` yields `["Also Hidden"]` with
    # the round-56 rollback and without it, which is the first time this
    # test's docstring claim above is actually true.
    closer = "````\n[[Hidden]]\n```\n[[Also Hidden]]\n````\n"
    assert 'class="wikilink"' not in render_page_html(closer, ["Hidden.md", "Also Hidden.md"])
    assert extract_wikilinks(closer) == []


def test_frontmatter_is_only_ever_the_block_the_document_opens_with():
    """`_FRONTMATTER_RE` is compiled with `re.DOTALL`, and its lazy `.*?` is
    the only thing keeping the YAML from running to the LAST `---` in the
    file. Round 51 measured that mutation surviving with the full suite
    green: nothing fed `split_frontmatter()` a page whose body contains a
    `---` line. It matters beyond cosmetics -- frontmatter drives
    `aliases:` resolution and the tag index, and the matched span is
    removed from the rendered body, so the greedy variant loses a page's
    whole first section into the YAML block.

    The `\\A` anchor was reported as the same gap and is NOT one on its
    own: re-measured, dropping it changes no output at all, because both
    call sites use `.match()`, which already anchors at 0 and never
    consults `^`. What the first case below actually pins is the PAIR --
    it fails for `.search()` with the anchor dropped (the rewrite the
    report names), and passes for either change alone.
    """
    # The `\A` anchor: a thematic break with a `key: value` line under it is
    # body, all of it.
    body_rule = "# Title\n\nsome text\n\n---\ntitle: not frontmatter\n---\n\nmore\n"
    meta, body = split_frontmatter(body_rule)
    assert meta == {}
    assert body == body_rule

    # The lazy `.*?`: a real block plus one later `---` keeps the first
    # section in the BODY.
    two_rules = "---\na: 1\n---\n\nbody\n\n---\n\nmore body\n"
    meta, body = split_frontmatter(two_rules)
    assert meta == {"a": 1}
    assert body == "\nbody\n\n---\n\nmore body\n"


def test_a_backslash_a_wikilink_claims_reaches_link_parts_intact():
    """Escapes were blanked by one unconditional sub over the whole
    document, ignoring mistune's leftmost rule.

    A wikilink triggering on `[` first consumes its span RAW, so the escape
    rule never runs inside it. Blanking there destroyed the match outright
    when the backslash sat before the closing `]]` -- a link the page
    really renders, missing from `PageRead.links`/backlinks/the graph --
    and silently RENAMED the extracted target otherwise, giving the graph a
    different node from the one the href points at.

    `_mask_escapes()` leaving those backslashes alone is what makes
    `markup.link_parts()` possible at all: the ONE escape that means
    something inside a wikilink -- GFM's table-pipe escape -- is a character
    this pass would otherwise have deleted before either side could read it.
    This test's own name said "is not an escape" until 2026-08-28, and the
    last two assertions asserted the bug: `[[Page\\|display]]` extracted as
    `Page\\` and rendered a red `/wiki/Page%5C` beside a `Page.md` that
    exists. Both now name `Page`, which is what the author wrote. Every
    OTHER backslash in a wikilink is still literal, and those cases are the
    ones this test keeps.
    """
    # A backslash no `|` follows is literal text, in every position.
    assert [link.target for link in extract_wikilinks("see [[Backup\\]] here\n")] == ["Backup\\"]
    assert _rendered_link_targets("see [[Backup\\]] here\n", []) == ["/wiki/Backup%5C"]
    assert [link.display for link in extract_wikilinks("[[Note|disp\\]]\n")] == ["disp\\"]
    assert [link.target for link in extract_wikilinks("[[Page\\_name]]\n")] == ["Page\\_name"]

    # ...and the one that IS an escape is removed, by both sides, in
    # whichever group abuts the pipe.
    assert [link.target for link in extract_wikilinks("[[Page\\|display]]\n")] == ["Page"]
    assert _rendered_link_targets("[[Page\\|display]]\n", ["Page.md"]) == ["/wiki/Page"]
    assert [link.heading for link in extract_wikilinks("[[Page#Heading\\|display]]\n")] == ["Heading"]

    # An escape NO wikilink claims is still blanked, exactly as rounds
    # 23/29/32 established -- the leftmost rule cuts both ways.
    assert extract_wikilinks("\\[[Target]]\n") == []
    assert [link.target for link in extract_wikilinks("\\\\[[Target]]\n")] == ["Target"]
    assert extract_tags("\\#nottag\n") == set()


def test_a_yaml_typed_frontmatter_tag_is_not_stringified_as_a_python_repr():
    """PyYAML resolves YAML 1.1 scalars, so `tags: [no]` arrives as
    `[False]` and `str()` produced the tag `"False"`.

    That is the phantom the `None` guard beside it exists for -- a name
    with no relationship to anything the author wrote. For `aliases:` it is
    worse than a phantom: two declared names collapsed into one wrong one,
    so neither real name resolved and a bogus one did.
    """
    content = "---\naliases: [no, Off]\ntags: [research, no]\n---\n\nbody\n"
    assert extract_tags(content) == {"research"}
    assert markup.extract_aliases(content) == []
    assert extract_tags("---\ntags: [on, off, 0755]\n---\n\nbody\n") == set()

    # Ordinary string values, both shapes, are untouched.
    assert extract_tags("---\ntags: a, b\n---\n\nbody\n") == {"a", "b"}
    assert markup.extract_aliases("---\naliases: [Sys Overview, Other]\n---\n\nbody\n") == ["Sys Overview", "Other"]


def test_the_escaped_trigger_branches_in_the_scanner_still_run():
    """`_scan_range()`'s escaped-`%%`/escaped-`$` branches were unreachable:
    `_mask_code()` blanked every escape pair before the scan could see one.

    They are live again because `_mask_escapes()` leaves an escape a
    WIKILINK claims alone, which is how one reaches the scanner intact.
    Both shapes below enter through a comment that opens outside a wikilink
    and closes inside it, so the scan resumes mid-span on a preserved
    backslash -- and both must agree with the renderer.
    """
    comment_case = "%%o [[q%%\\%%see [[Target]] end%%\n"
    assert _rendered_link_targets(comment_case, ["Target.md"]) == ["/wiki/Target"]
    assert [link.target for link in extract_wikilinks(comment_case)] == ["Target"]

    math_case = "%%o [[q%%\\$ #livetag $\n"
    assert extract_tags(math_case) == {"livetag"}


def test_an_html_block_opener_after_a_blockquote_is_not_a_lazy_continuation():
    """A CommonMark §4.6 raw-HTML opener INTERRUPTS the quote's paragraph.

    Round 47 stopped resetting the chunk splitter's blockquote flags on any
    non-blank, non-`>`, non-block-start line, calling every one of them a
    lazy continuation. An HTML-block opener is not one, so the `>` line
    AFTER it no longer force-started a fresh chunk: one chunk then spanned a
    boundary the renderer really has, the backticks either side of it paired
    across it, and `_mask_code_spans()` blanked a link and a tag the page
    renders live.
    """
    content = "> tail ` tick\n> quote #a1 [[Real Page]]\n<div>\n> tail ` tick\n"
    assert _rendered_link_targets(content, ["Real Page.md"]) == ["/wiki/Real%20Page"]
    assert [link.target for link in extract_wikilinks(content)] == ["Real Page"]
    assert extract_tags(content) == {"a1"}

    # `<span>` is INLINE -- markdown inside it really is parsed, and it must
    # keep behaving like the ordinary lazy continuation round 47 fixed.
    # `markup._HTML_BLOCK_OPEN_RE` gets its tag list from mistune's own
    # `BLOCK_TAGS`/`PRE_TAGS`, which is what keeps that distinction honest.
    inline = "> quote\n<span>x</span>\n> [!note] [[Real Page]] #a1\n"
    assert _rendered_link_targets(inline, ["Real Page.md"]) == ["/wiki/Real%20Page"]
    assert [link.target for link in extract_wikilinks(inline)] == ["Real Page"]
    assert extract_tags(inline) == {"a1"}


def test_a_bare_blockquote_line_closes_the_paragraph_not_the_quote():
    """`>` alone is a blank line INSIDE the quote, so the next `> [!type]`
    line is ordinary paragraph text, not a fresh callout.

    The chunk splitter zeroed its blockquote DEPTH there, so that line
    looked one level deeper than nothing and the callout branch excluded its
    whole marker+title line from every chunk as an inert, never-inline-
    parsed title -- while mistune, still inside the open quote, renders it
    with the `[!note]` literal and its link and tag LIVE. Round 47's own
    comment asserted the opposite ("bare `>` lines ... genuinely close the
    quote"), which is why nobody had looked at it.
    """
    for content in (
        ">\n> [!note] Title [[Theta]] #theta\n",
        "> quote\n>\n> [!note] Later [[Theta]] #theta\n",
        "> a\n>\n> b\n>\n> [!note] X [[Theta]] #theta\n",
    ):
        assert _rendered_link_targets(content, ["Theta.md"]) == ["/wiki/Theta"], content
        assert [link.target for link in extract_wikilinks(content)] == ["Theta"], content
        assert extract_tags(content) == {"theta"}, content

    # A marker one level DEEPER than the still-open quote really does open a
    # fresh callout, and its title stays inert -- keeping the depth rather
    # than zeroing it is what tells the two apart.
    deeper = "> quote\n>\n> > [!note] Deep [[Theta]] #theta\n"
    assert _rendered_link_targets(deeper, ["Theta.md"]) == []
    assert extract_wikilinks(deeper) == []
    assert extract_tags(deeper) == set()

    # Round 36's own reason for this branch is untouched: a bare `>` still
    # ends the paragraph, so no span pairs across it.
    assert extract_wikilinks("> [[Pa\n>\n> ge]] link\n") == []
    assert extract_tags("> %%hidden\n>\n> #realtag%%\n") == {"realtag"}


def test_a_tag_in_a_footnote_definitions_second_paragraph_survives_an_unclosed_span():
    """The tag pass scanned a definition's whole span instead of
    intersecting it with the chunks, and DELETED a rendered tag.

    Its round-47 twin `_scan_footnote_definitions()` documents that
    intersection as load-bearing and is pinned by
    `test_extract_wikilinks_a_footnote_definition_link_cannot_cross_a_blank_line`.
    Without it here, `_COMMENT_RE` (DOTALL) and `_WIKILINK_RE` (its classes
    admit `\\n`) paired across a blank line inside the definition -- a span
    mistune never forms -- and everything in the fabricated span was blanked.
    """
    from moziwiki.render import render_page_html

    for content in (
        "ref[^1]\n\n[^1]: note %%draft\n\n revisit #realtag later%% done\n",
        "ref[^1]\n\n[^1]: note [[Some Page\n\n more #realtag text]] end\n",
    ):
        assert 'class="wikitag" href="/tags/realtag"' in render_page_html(content, []), content
        assert extract_tags(content) == {"realtag"}, content

    # A comment that really does close inside ONE paragraph of a definition
    # still hides its tag -- the round-47 behaviour this must not undo.
    hidden = "ref[^1]\n\n[^1]: note %% #hiddentag %% end\n"
    assert 'class="wikitag"' not in render_page_html(hidden, [])
    assert extract_tags(hidden) == set()


def test_retarget_leaves_an_attachment_embed_alone():
    """`![[report.xlsx]]` is not a link to a page, and `retarget_wikilinks()`
    was the one consumer of the scan that did not say so.

    `resolve_target_path()` appends `.md`, so the embed resolved to the page
    `report.xlsx.md` whenever such a page existed -- the shape
    `get_backlinks()`'s own `is_asset_embed` comment names -- and moving that
    page rewrote the live attachment embed into a page transclusion, losing
    the reader's download/preview and orphaning the attachment.
    """
    path_index = build_target_index(["report.xlsx.md", "Other.md"])
    link_index = build_target_index(["archive/Report notes.md", "Other.md"])
    content = "See [[report.xlsx.md]] and the file ![[report.xlsx]].\n"
    rewritten, count = markup.retarget_wikilinks(
        content,
        old_path="report.xlsx.md",
        new_path="archive/Report notes.md",
        path_index=path_index,
        link_index=link_index,
    )
    assert rewritten == "See [[Report notes.md]] and the file ![[report.xlsx]].\n"
    assert count == 1

    # A PAGE transclusion is still rewritten -- the exclusion is about the
    # EXTENSION, exactly as `is_asset_embed()` and `render.py` both scope it.
    page_index = build_target_index(["Old.md"])
    assert markup.retarget_wikilinks(
        "See ![[Old]] and [[Old]].\n",
        old_path="Old.md",
        new_path="New.md",
        path_index=page_index,
        link_index=build_target_index(["New.md"]),
    ) == ("See ![[New]] and [[New]].\n", 2)

    # An ESCAPED `!` is not an embed marker at all, so `[[report.xlsx]]`
    # there really is a link to the page and still moves with it.
    assert markup.retarget_wikilinks(
        "x \\![[report.xlsx]] y\n",
        old_path="report.xlsx.md",
        new_path="N.md",
        path_index=path_index,
        link_index=build_target_index(["N.md"]),
    ) == ("x \\![[N]] y\n", 1)


def test_a_link_inside_an_opaque_inline_html_token_is_not_a_link():
    """mistune consumes an HTML comment, a processing instruction, a
    declaration and a CDATA section WHOLE, and this app renders with
    `escape=True`, so nothing inside one is ever inline-parsed.

    The extractors read live wikilink and tag syntax straight out of them
    and fed `check_links`/`/graph`/`/tags/<tag>` a link and a tag no reader
    can find anywhere on the page. Commenting a link out with `<!-- -->` is
    the standard mechanism in the GitHub-Wiki-sourced half of this vault.
    """
    from moziwiki.render import render_page_html

    for content in (
        "<!-- #alpha [[Kappa]] -->\n",
        "a <!-- #alpha [[Kappa]] --> b\n",
        'x <b class="[[Kappa]] #alpha"> y\n',
        "x <?php [[Kappa]] #alpha ?> y\n",
        "x <!DOCTYPE [[Kappa]] #alpha> y\n",
        "x <![CDATA[ [[Kappa]] #alpha ]]> y\n",
    ):
        html = render_page_html(content, ["Kappa.md"])
        assert 'class="wikilink' not in html, content
        assert 'class="wikitag"' not in html, content
        assert extract_wikilinks(content) == [], content
        assert extract_tags(content) == set(), content

    # An OPEN/CLOSE TAG is only the tag: markdown between `<b>` and `</b>`
    # really is parsed, and blanking the tags must not touch it.
    live = "x <b>[[Kappa]] #alpha</b> y\n"
    assert _rendered_link_targets(live, ["Kappa.md"]) == ["/wiki/Kappa"]
    assert [link.target for link in extract_wikilinks(live)] == ["Kappa"]
    assert extract_tags(live) == {"alpha"}

    # Leftmost-trigger-wins still decides who owns an overlap, so a real
    # link whose TARGET contains `<!-- -->` is not cut in half, and an
    # unclosed `<!--` forms no token at all.
    assert [link.target for link in extract_wikilinks("x [[A<!-- -->B]] y\n")] == ["A<!-- -->B"]
    assert [link.target for link in extract_wikilinks("x <!-- unclosed [[Kappa]]\n")] == ["Kappa"]


#: Non-`>` lines that END an open blockquote in mistune, and lines that do
#: NOT. `BlockParser.extract_block_quote()` is the authority: its `break_sc`
#: is `blank_line | thematic_break | fenced_code | list | block_html`, and
#: everything else is a lazy continuation that keeps the quote open. The
#: chunk splitter's two blockquote flags answer exactly this question, and
#: rounds 47, 48 and 49 each found the same mismatch again -- so the shapes
#: live in one table rather than one test per round, and the next one goes
#: here.
_LINES_THAT_CLOSE_AN_OPEN_BLOCKQUOTE = (
    "",  # blank line
    "***",  # thematic break
    "- item",  # list
    "5. item",  # list, start value != 1 -- round 49
    "1. item",  # list, start value 1
    "<!-- c -->",  # block_html, CommonMark type 2 -- round 49
    "<!DOCTYPE html>",  # block_html, type 4 -- round 49
    "<![CDATA[ z ]]>",  # block_html, type 5 -- round 49
    "<?php p ?>",  # block_html, type 3 -- round 49
    '<div class="x">',  # block_html, type 6
)
_LINES_THAT_LEAVE_AN_OPEN_BLOCKQUOTE_OPEN = (
    "## H2",  # an ATX heading is not in the break set -- round 49
    "para",  # an ordinary lazy continuation -- round 47
    ">",  # a bare marker closes the PARAGRAPH, not the quote -- round 48
    "<span>x</span>",  # an inline tag is not a block at all
    "<pre>y</pre>",  # type 1 is in `PRE_TAGS`, NOT in `BLOCK_HTML` -- round 49
    "$$E=mc^2$$",  # block math is a plugin rule, absent from the break set -- round 49
)


@pytest.mark.parametrize("interrupter", _LINES_THAT_CLOSE_AN_OPEN_BLOCKQUOTE)
def test_a_line_that_closes_the_quote_makes_the_next_callout_marker_a_real_callout(interrupter):
    """When the quote really is closed, the `> [!type] Title` line after it
    opens a FRESH callout -- and `callout.py` escapes a title verbatim, so
    the link and tag written in one are inert and must not be extracted."""
    content = f"> quote\n{interrupter}\n> [!note] Title [[Delta]] #tfive\n"
    assert _rendered_link_targets(content, ["Delta.md"]) == [], interrupter
    assert extract_wikilinks(content) == [], interrupter
    assert extract_tags(content) == set(), interrupter


@pytest.mark.parametrize("interrupter", _LINES_THAT_LEAVE_AN_OPEN_BLOCKQUOTE_OPEN)
def test_a_line_that_leaves_the_quote_open_leaves_the_next_marker_ordinary_prose(interrupter):
    """The quote is still open at the same depth, so the `> [!type] Title`
    line is not a fresh callout: mistune renders it as paragraph text with
    the `[!type]` literal and its link and tag LIVE.

    Zeroing the splitter's blockquote depth there excluded that whole line
    from every chunk as an inert callout title, deleting a real link and a
    real tag from `PageRead.links`, `get_backlinks()`, the graph and
    `/tags/<tag>` -- the direction this module's masking rules exist to
    avoid.
    """
    content = f"> quote\n{interrupter}\n> [!note] Title [[Delta]] #tfive\n"
    assert _rendered_link_targets(content, ["Delta.md"]) == ["/wiki/Delta"], interrupter
    assert [link.target for link in extract_wikilinks(content)] == ["Delta"], interrupter
    assert extract_tags(content) == {"tfive"}, interrupter


def test_a_raw_html_block_the_renderer_ends_also_ends_the_scan():
    """A CommonMark §4.6 type-1..5 HTML block ends at an explicit closing
    marker, and the next line starts a fresh block.

    Round 48 made mistune's four opaque INLINE-HTML tokens opaque to these
    extractors too, and four of that pattern's alternatives (and the
    open-tag alternative's quoted attribute value) match ACROSS newlines.
    Nothing gave the chunk splitter a boundary at the block the renderer
    really ends, so one token spanned a paragraph break mistune really
    makes and every wikilink and tag inside it was BLANKED -- the deletion
    direction, reached through the mask added to fix the opposite problem.
    """
    for name, body in {
        "declaration": "Note <!-- x\n<!DOCTYPE html>\n[[Real Page]] #realtag -->\n",
        "CDATA section": "Note <!-- x\n<![CDATA[ z ]]>\n[[Real Page]] #realtag -->\n",
        "pre block": "Note <!-- x\n<pre>y</pre>\n[[Real Page]] #realtag -->\n",
        "processing instruction": "Note <?php x\n<!DOCTYPE html>\n[[Real Page]] #realtag ?>\n",
        "unbalanced attribute quote": 'See <b class="x\n<!DOCTYPE html>\n[[Real Page]] #realtag y">\n',
        "comment between two stray backticks": "text ` here [[Real Page]] #realtag\n<!-- c -->\nmore ` text\n",
    }.items():
        assert _rendered_link_targets(body, ["Real Page.md"]) == ["/wiki/Real%20Page"], name
        assert [link.target for link in extract_wikilinks(body)] == ["Real Page"], name
        assert extract_tags(body) == {"realtag"}, name

    # The other half: what is INSIDE such a block is raw HTML at any
    # length, so nothing in one is a link or a tag.
    for inside in (
        "<pre>\n[[Kappa]] #alpha\n</pre>\n",
        "<!--\n[[Kappa]] #alpha\n-->\n",
        "<!DOCTYPE [[Kappa]] #alpha>\n",
    ):
        assert _rendered_link_targets(inside, ["Kappa.md"]) == [], inside
        assert extract_wikilinks(inside) == [], inside
        assert extract_tags(inside) == set(), inside


def test_a_block_math_span_written_on_one_line_is_a_block_boundary():
    """mistune's `BLOCK_MATH_PATTERN` has two alternatives and this module
    modelled only the multi-line one.

    The single-line form interrupts an open paragraph just the same, so a
    `$$` written in the prose above -- a price, say -- paired with the
    BLOCK's opening `$$` and `_MATH_RE` consumed everything between as
    opaque math, deleting a live wikilink and a live tag.
    """
    content = "cost is $$100 per #seat and [[Real Page]]\n$$E=mc^2$$\n"
    assert _rendered_link_targets(content, ["Real Page.md"]) == ["/wiki/Real%20Page"]
    assert [link.target for link in extract_wikilinks(content)] == ["Real Page"]
    assert extract_tags(content) == {"seat"}

    # Its own content is opaque math, exactly like the multi-line form's.
    opaque = "$$[[Kappa]] #alpha$$\n"
    assert _rendered_link_targets(opaque, ["Kappa.md"]) == []
    assert extract_wikilinks(opaque) == []
    assert extract_tags(opaque) == set()


def test_an_unreferenced_footnote_definition_renders_nothing_and_yields_nothing():
    """Both footnote passes rest on "the definition's own text is not gone:
    it is rendered in the page's `<section class="footnotes">`". That holds
    only for a definition some inline `[^key]` REFERENCES.

    mistune emits that section from `state.env["footnotes"]`, which only
    the inline `footnote_ref` rule appends to, so an unreferenced
    definition is stashed, spliced out of its paragraph and never rendered.
    The extractors reported its link and its tag anyway -- an edge in
    `/graph`, a backlink, and a `/tags/<tag>` entry for a page that renders
    literally nothing.
    """
    from moziwiki.render import render_page_html  # noqa: PLC0415

    orphan = "[^1]: note [[Kappa]] #kt\n"
    assert render_page_html(orphan, ["Kappa.md"]) == ""
    assert extract_wikilinks(orphan) == []
    assert extract_tags(orphan) == set()

    # Referenced, and it renders -- the case round 47 added both passes for.
    referenced = "ref[^1]\n\n[^1]: note [[Kappa]] #kt\n"
    assert [link.target for link in extract_wikilinks(referenced)] == ["Kappa"]
    assert extract_tags(referenced) == {"kt"}

    # `_REF_FOOTNOTE_RE` is a LINE SHAPE and over-matches on purpose, so
    # "renders nothing" is only concluded for a definition mistune's own
    # block rule can claim. Inside a list item, a quote or a callout body
    # the same line is ordinary text and its link really is live.
    for name, body in {
        "list item": "1. item\n[^1]: def [[Kappa]] #kt\n",
        "blockquote": "> quote\n[^1]: def [[Kappa]] #kt\n",
        "callout body": "> [!note] T\n[^1]: def [[Kappa]] #kt\n",
    }.items():
        assert _rendered_link_targets(body, ["Kappa.md"]) == ["/wiki/Kappa"], name
        assert [link.target for link in extract_wikilinks(body)] == ["Kappa"], name
        assert extract_tags(body) == {"kt"}, name


# -- regression tests for confirmed round-50 audit findings: seven more ways
# the extractors disagreed with the renderer about where a BLOCK begins and
# ends, and about which characters the block parser had already eaten. Same
# invariant as every section above -- `render_page_html()` is the oracle.


def test_a_raw_html_block_that_ends_before_its_chunk_does_not_blank_the_rest():
    """`_mask_code()` blanked a whole chunk whose first line opened a raw
    HTML block. That is right for a type-6 block, which ends at the blank
    line every chunk already ends at; it is wrong for the CommonMark
    type-1..5 blocks that end at an explicit CLOSING MARKER, where the
    renderer starts a fresh block on the very next line and parses its
    markdown.

    Two shapes reach it. Two `<pre>` blocks back to back defeat
    `_raw_html_block_lines()`'s own coverage (the first is declined by the
    stranding check, so the second's "straight after another such block"
    test -- membership in `covered` -- says no), leaving the whole document
    as one chunk headed by an opener. And a `PRE_TAG` inside a quote is not
    in mistune's `BLOCK_HTML` break set at all, so the quote stays OPEN and
    the following unprefixed line is a lazy continuation rendered as
    markdown inside it.
    """
    two_blocks = "<pre>\n</pre>\n<pre>\n</pre>\n[[Delta]] #dtag\n"
    assert _rendered_link_targets(two_blocks, ["Delta.md"]) == ["/wiki/Delta"]
    assert [link.target for link in extract_wikilinks(two_blocks)] == ["Delta"]
    assert extract_tags(two_blocks) == {"dtag"}

    quoted = "> <pre>x</pre>\n#realtag [[Alpha]]\n"
    assert _rendered_link_targets(quoted, ["Alpha.md"]) == ["/wiki/Alpha"]
    assert [link.target for link in extract_wikilinks(quoted)] == ["Alpha"]
    assert extract_tags(quoted) == {"realtag"}

    # The other half: a block's own interior is raw HTML at any length, and
    # one with NO closer really does run to the end of the document.
    for inside in (
        "<pre>\n[[Kappa]] #alpha\n</pre>\n",
        "<pre>\n[[Kappa]] #alpha\n",
        "<div>\n[[Kappa]] #alpha\n",
        "<!--\n[[Kappa]] #alpha\n-->\n",
    ):
        assert _rendered_link_targets(inside, ["Kappa.md"]) == [], inside
        assert extract_wikilinks(inside) == [], inside
        assert extract_tags(inside) == set(), inside


#: Lines that open a CommonMark type-7 raw HTML block in mistune -- a
#: complete open or close tag alone on its line, at a block start. Every one
#: renders its next line as escaped literal text.
_TYPE7_OPENERS = (
    "<br>",
    "<span>",
    "</span>",
    '<span class="hl">',
    "<span class='y'>",
    "<span attr>",
    "<span >",
    "<span> ",
    '<img src="d.png" width="300">',
    "<img src=d.png>",
    "<kbd>",
    "</kbd>",
    "<my-tag>",
    "<x1>",
    "  <span>",
)

#: Lines that look close but are NOT type-7 openers, so the markdown after
#: them is live. `<br/>`/`<span/>` are in this half because mistune's own
#: `_OPEN_TAG_END` has no `/` before its `>` -- CommonMark says otherwise
#: and the renderer is the authority here. Four leading spaces make the
#: line indented code instead.
_NOT_TYPE7_OPENERS = (
    "<br/>",
    "<br />",
    "<span/>",
    "<kbd>Ctrl</kbd>",
    "<span>x",
    "x<span>",
    "< span>",
    "    <span>",
)


@pytest.mark.parametrize("opener", _TYPE7_OPENERS)
def test_a_type_7_html_block_opener_makes_the_lines_under_it_phantoms(opener):
    """`_HTML_BLOCK_OPEN_RE` is built from `BLOCK_TAGS`/`PRE_TAGS`, i.e.
    CommonMark type 6 only, and its own comment claimed that markdown
    inside `<span>`/`<br>` IS parsed. It is not, when they open a block:
    `parse_raw_html`'s rule-7 branch takes any other tag name alone on a
    line and runs a raw-HTML block to the next blank line.

    So every `[[Link]]` and `#tag` under one was counted while the reader
    was shown escaped literal text -- a `/graph` edge nobody wrote, a
    `/check-links` "missing page" invented out of it, and
    `retarget_wikilinks()` rewriting the literal text a reader can see.
    """
    content = f"{opener}\nSee [[Alpha]] and #realtag\n"
    assert _rendered_link_targets(content, ["Alpha.md"]) == [], opener
    assert extract_wikilinks(content) == [], opener
    assert extract_tags(content) == set(), opener


@pytest.mark.parametrize("opener", _TYPE7_OPENERS + _NOT_TYPE7_OPENERS)
def test_a_type_7_opener_may_not_interrupt_a_paragraph(opener):
    """Type 7 is the one HTML block kind CommonMark forbids from
    interrupting a paragraph, and `parse_raw_html` enforces it with
    `state.append_paragraph()`. With a paragraph open above it, every
    spelling above is ordinary inline text and its link and tag are live --
    which is what makes asking this only of a line that STARTS a chunk the
    whole of the fix.
    """
    content = f"Intro para.\n{opener}\nSee [[Alpha]] and #realtag\n"
    assert _rendered_link_targets(content, ["Alpha.md"]) == ["/wiki/Alpha"], opener
    assert [link.target for link in extract_wikilinks(content)] == ["Alpha"], opener
    assert extract_tags(content) == {"realtag"}, opener


@pytest.mark.parametrize("opener", _NOT_TYPE7_OPENERS)
def test_a_line_that_is_not_a_type_7_opener_leaves_the_next_line_live(opener):
    """The other half of the same table, and the one that makes the fix a
    fix rather than a wider mask: none of these opens a block, so the
    markdown under them is parsed and must still be extracted."""
    content = f"{opener}\nSee [[Alpha]] and #realtag\n"
    assert _rendered_link_targets(content, ["Alpha.md"]) == ["/wiki/Alpha"], opener
    assert [link.target for link in extract_wikilinks(content)] == ["Alpha"], opener
    assert extract_tags(content) == {"realtag"}, opener


def test_a_tag_at_the_head_of_a_cell_or_a_quote_line_is_still_a_tag():
    """`_TAG_RE`'s `(?<!\\S)` lookbehind was applied to the RAW body, so it
    read a character mistune's block parser had already eaten -- a table
    cell's `|`, a quote line's `>`. mistune runs its own identical
    lookbehind against the cell's or the quote's extracted content, where
    that position really is start-of-string, so it emits a live tag chip
    and `extract_tags()` returned nothing. Padding the cell or the marker
    was the only difference between agreeing and not.
    """
    for name, body in {
        "unpadded table cell": "| Page | Tags |\n|---|---|\n|Home|#realtag|\n",
        "quote line": "> note\n>#realtag\n",
        "twice-nested quote line": ">>#realtag\n",
        "callout body line": "> [!note] T\n>#realtag\n",
        "quote inside a list": "- x\n\n  >#realtag\n",
    }.items():
        assert extract_tags(body) == {"realtag"}, name

    # The lookbehind's original job is untouched: a `>` or a `|` that is
    # ordinary INLINE text still refuses the tag, exactly as mistune does.
    for name, body in {
        "a greater-than in prose": "a>#realtag\n",
        "a pipe in prose": "a|#realtag\n",
    }.items():
        assert extract_tags(body) == set(), name

    # A row wider than the header is still a row; its surplus cells are folded
    # into the last one, where both tags render.
    assert extract_tags("| a |\n|---|\n|#realtag|#other|\n") == {"realtag", "other"}


def test_a_whole_line_embed_is_a_block_boundary_for_the_scan_too():
    """A whole-line `![[...]]` has been a real mistune BLOCK rule since
    round 47, and `_split_into_scan_chunks()` had no boundary at one. A
    `%%` above and a `%%` below therefore paired inside one chunk and the
    embed between them was scanned as hidden comment text -- while the
    renderer, which cannot pair them across the block, shows the embed and
    two literal `%%` lines.
    """
    from moziwiki.render import render_page_html  # noqa: PLC0415

    content = "%%\n![[Note]]\n%%\n"
    assert '<a href="/wiki/Note">Note</a>' in render_page_html(content, ["Note.md"])
    assert [link.target for link in extract_wikilinks(content)] == ["Note"]

    # The rule is registered on the DOCUMENT's block parser only, so inside
    # an open list item or quote the same line renders INLINE, one
    # paragraph with the text around it -- and there the two `%%` really do
    # pair, so the embed really is hidden.
    for name, body in {
        "list item": "- item\n%%\n![[Note]]\n%%\n",
        "blockquote": "> quote\n%%\n![[Note]]\n%%\n",
    }.items():
        assert extract_wikilinks(body) == [], name


def test_a_link_reference_definition_renders_nothing_and_yields_nothing():
    """mistune's `ref_link` rule consumes `[label]: /url "title"` into
    `state.env` and emits NOTHING -- the destination and the title only
    ever reappear inside some OTHER link's attributes. Both extractors read
    the line as prose, so `#anchor` (the standard reference-style in-page
    idiom) became a tag on `/tags/<anchor>` and a `[[Wikilink]]` in a title
    became a `check_links` "missing page" for text the renderer never
    shows. Same phantom class `_mask_code()` exists for, one construct over
    from the footnote definition already masked for exactly this reason.
    """
    for name, body in {
        "anchor destination": "See [the intro][intro].\n\n[intro]: #introduction\n",
        "wikilink in the title": 'See [docs][d].\n\n[d]: /wiki/Guide "[[Guide]] overview"\n',
        "unreferenced label": 'Body.\n\n[label]: /x "[[Missing.md]]"\n',
        "no space after the colon": "[2]:[[Alpha]]",
        "a run of definitions": '[a]: /x\n[b]: /y "[[Guide]] t"\n',
        "a title on its own line": '[a]: /x\n   "[[Guide]] title"\n',
    }.items():
        assert _rendered_link_targets(body, ["Guide.md", "Alpha.md"]) == [], name
        assert extract_wikilinks(body) == [], name
        assert extract_tags(body) == set(), name

    # A definition may not interrupt a paragraph (`parse_ref_link` calls
    # `state.append_paragraph()` first), so this one is ordinary text and
    # its link is live -- the direction the mask must never take.
    live = 'Intro\n[a]: /x "[[Guide]]"\n'
    assert _rendered_link_targets(live, ["Guide.md"]) == ["/wiki/Guide"]
    assert [link.target for link in extract_wikilinks(live)] == ["Guide"]


def test_a_blanked_footnote_definition_is_not_a_blank_line_for_the_code_mask():
    """`_scan_real_content()` hands `_mask_code()` a footnote-MASKED copy,
    and `_mask_code()` had no way to be told otherwise, so it passed that
    same copy on as `_mask_indented_code_blocks()`'s `source`. A definition
    blanked to spaces reads there as a BLANK LINE -- the one shape that
    opens an indented-code run -- so the line under it was masked as code
    even though indented code cannot interrupt an open paragraph and
    mistune renders it as a lazy continuation.

    Two claims in the module were measurably false while it did:
    "it masks less than CommonMark would, never more", and "decisions come
    from `source` (the original text)". The tag half is what makes it
    visible: `extract_tags()` re-scans without the footnote mask, so the
    two extractors contradicted each other about one paragraph.
    """
    for name, indent in {"five spaces": "     ", "a tab": "\t"}.items():
        content = f"Some claim.[^1]\n[^1]: the source\n{indent}[[Alpha]] #realtag\n"
        assert _rendered_link_targets(content, ["Alpha.md"]) == ["/wiki/Alpha"], name
        assert [link.target for link in extract_wikilinks(content)] == ["Alpha"], name
        assert extract_tags(content) == {"realtag"}, name

    # Real indented code after a real blank line is still masked.
    still_code = "para\n\n     [[Alpha]] #realtag\n"
    assert _rendered_link_targets(still_code, ["Alpha.md"]) == []
    assert extract_wikilinks(still_code) == []


def test_a_footnote_reference_the_masker_over_matched_still_counts_as_a_reference():
    """`_footnote_definitions_that_render()` decides a definition "renders
    nothing" when no inline `[^key]` references it, and computed that set
    over the footnote-MASKED copy -- a mask that is deliberately an
    OVER-matcher on a LINE SHAPE. So a `[^key]` mistune parses as INLINE
    content, but which happens to sit at column 0 on a definition-shaped
    line, was blanked before the reference scan could see it, and the real
    definition of that key above was judged unreferenced and deleted.

    Round 49 taught `_footnote_definition_is_standalone()` about a
    definition inside a list item, a quote or a callout body and did not
    teach this scan. The second shape is the same check's own chaining:
    "immediately after another definition" was believed even when that
    other one had itself been judged NOT standalone, so standalone-ness
    propagated into a list item.
    """
    from moziwiki.render import render_page_html  # noqa: PLC0415

    reference_in_a_list = "[^1]: [[Gamma]]\n- i\n[^1]: x"
    assert 'href="/wiki/Gamma"' in render_page_html(reference_in_a_list, ["Gamma.md"])
    assert [link.target for link in extract_wikilinks(reference_in_a_list)] == ["Gamma"]

    chained_into_a_list = "1.\n[^a]: \n[^1]: [[a]]"
    assert 'href="/wiki/a"' in render_page_html(chained_into_a_list, ["a.md"])
    assert [link.target for link in extract_wikilinks(chained_into_a_list)] == ["a"]

    # Round 49's own case is untouched: a definition nothing references
    # renders literally nothing and must still yield nothing.
    orphan = "[^1]: note [[Kappa]] #kt\n"
    assert render_page_html(orphan, ["Kappa.md"]) == ""
    assert extract_wikilinks(orphan) == []
    assert extract_tags(orphan) == set()


# -- round 53: GFM's table-pipe escape inside a wikilink ---------------------


#: Every spelling this module and `render.py` have to agree about when a
#: backslash meets a wikilink's display pipe, as
#: `(link, expected_target, expected_heading)`.
#:
#: The rule is one sentence -- when the match really contains a `|`, one
#: trailing backslash comes off whichever group ABUTS it -- and the rows
#: below are the four ways that sentence can be got wrong, which is why they
#: are a table and not four tests. Strip unconditionally and `[[Backup\]]`
#: loses a backslash the author typed. Strip after `.strip()` and
#: `[[Page.md\ |x]]` loses one that escapes nothing. Strip greedily and
#: `[[Page.md\\|x]]` loses the escaped BACKSLASH as well as the escape.
#: Strip the target when a heading is present and `[[Page#H\|x]]` renames
#: the page instead of the anchor.
_PIPE_ESCAPE_SPELLINGS = [
    # The escape, in each group that can abut the pipe.
    (r"[[Page.md\|shown]]", "Page.md", None),
    (r"[[Page.md#H\|shown]]", "Page.md", "H"),
    (r"[[Page.md#^blk\|shown]]", "Page.md", "^blk"),
    # Whitespace inside the brackets is still the author's, and is still
    # stripped -- the escape comes off first, the strip runs after.
    (r"[[ Page.md \|shown]]", "Page.md", None),
    (r"[[Page.md# H \|shown]]", "Page.md", "H"),
    # NOT an escape: the backslash does not abut the pipe. CommonMark
    # escapes punctuation and a space is not punctuation, and mistune's
    # table plugin agrees: a space ends the run of backslashes it counts.
    ("[[Page.md\\ |shown]]", "Page.md\\", None),
    # NOT an escape: `\\` is an escaped BACKSLASH, and the `|` after it is
    # live (an even backslash count). Exactly one backslash comes off,
    # leaving the one the author escaped into existence.
    (r"[[Page.md\\|shown]]", "Page.md\\", None),
    (r"[[Page.md#H\\|shown]]", "Page.md", "H\\"),
    # NOT an escape: no `|` in the match at all, so nothing is escaping
    # anything and a target may legitimately end in a backslash.
    (r"[[Page.md\]]", "Page.md\\", None),
    (r"[[Page.md#H\]]", "Page.md", "H\\"),
    # A display pipe with no backslash at all: unchanged in both
    # directions.
    (r"[[Page.md|shown]]", "Page.md", None),
    (r"[[Page.md#H|shown]]", "Page.md", "H"),
]


@pytest.mark.parametrize(("link", "target", "heading"), _PIPE_ESCAPE_SPELLINGS)
@pytest.mark.parametrize("context", ["paragraph", "table cell"])
def test_the_table_pipe_escape_is_honoured_wherever_commonmark_honours_it(
    link: str, target: str, heading: str | None, context: str
):
    """Regression test for a confirmed round-52 audit finding, deferred out
    of that round because it could not land in one file.

    The wikilink rule was the ONE inline construct in this pipeline that
    ignored a backslash escape. `[[Page.md\\|shown]]` in a table cell linked
    to `/wiki/Page.md%5C` -- red beside a `Page.md` that exists, a phantom
    node in `/graph` and `check_links`, and no backlink on the real page;
    `![[logo.png\\|label]]` stopped ending in an embeddable extension and left
    the attachment world entirely; and `[[Page.md#^blk\\|shown]]` resolved
    blue with an anchor (`#blk\\`) nothing on the page answers to, reported as
    fine by everything. All three are one cause: a wikilink match claims its
    whole span RAW, so mistune's own `escape` rule never runs inside it.

    **The escape is honoured in both contexts, and the renderer is the
    oracle for that.** `\\|` is a CommonMark backslash escape of ASCII
    punctuation, which mistune applies in every inline context -- measured
    on this pipeline, `a \\| b` renders `<p>a | b</p>` and `| x \\| y |` is
    one cell reading `x | y` -- and GFM adds one more use for it when it
    splits a table row. So the fix is not table-scoped, and could not be:
    `_split_table_cells()` splits without unescaping, so a cell's text
    reaches the inline parser byte-identical to the same text in a
    paragraph, and mistune's `InlineState` carries no table-cell flag.
    Scoping it would mean re-implementing GFM table detection inside
    `markup.py` -- the hand-copied grammar this module's shared
    `WIKILINK_TEXT_*` classes exist to prevent.

    **The residual, with its number.** The unescape therefore also fires
    outside a table, where the backslash was not needed. A wikilink whose
    target or heading really ends in a backslash AND carries a display alias
    must now be written `\\\\`. Measured cost on the real vault: 113 pages,
    ZERO wikilinks with a backslash anywhere in the target or heading before
    or after, and the rendered HTML of all 113 is byte-identical
    (SHA-256 per page) across the change. Measured blast radius on an
    exhaustive 6,000-case sweep of target x heading x display x embed x five
    block contexts: 1,934 cases change, and every one of them has a display
    group whose abutting group ends in a backslash -- zero outside the rule.
    """
    known = ["Page.md", "Page.md\\.md"]
    content = f"| c |\n|---|\n| {link} |\n" if context == "table cell" else f"see {link} here\n"

    links = extract_wikilinks(content)
    assert [(x.target, x.heading) for x in links] == [(target, heading)], content

    # ...and the renderer, which is the half that decides what a reader
    # clicks, names the same page and the same anchor.
    from moziwiki.render import _heading_fragment, render_page_html  # noqa: PLC0415

    html = render_page_html(content, known)
    href = unquote(re.findall(r'<a class="wikilink[^"]*" href="([^"]*)"', html)[0])
    assert href == unquote(page_url(normalize_wikilink_target(target))) + _heading_fragment(heading or ""), html
    if context == "table cell":
        assert "<table" in html, html


def test_the_escape_survives_a_move_so_the_table_does_too():
    """`retarget_wikilinks()` slices the target span out of the ORIGINAL
    bytes, so the tail it writes back has to be measured as the remainder,
    not as trailing whitespace.

    The obvious spelling -- `len(raw) - len(raw.rstrip())` -- is zero for
    `[[Old.md\\|shown]]`, so `move_page()` would rewrite the cell to
    `[[New.md|shown]]`: an unescaped pipe, which does not split the cell but
    kills the whole table. A move silently destroying a table on a page it
    only meant to retarget is the failure this pins.
    """
    index = build_target_index(["Old.md", "New.md"])
    from moziwiki.render import render_page_html  # noqa: PLC0415

    for before, after in (
        ("| c |\n|---|\n| [[Old.md\\|shown]] |\n", "| c |\n|---|\n| [[New.md\\|shown]] |\n"),
        ("| c |\n|---|\n| [[ Old.md \\|shown]] |\n", "| c |\n|---|\n| [[ New.md \\|shown]] |\n"),
        ("| c |\n|---|\n| [[Old.md#H\\|shown]] |\n", "| c |\n|---|\n| [[New.md#H\\|shown]] |\n"),
        # No escape to preserve: the old expression and the new one agree.
        ("see [[ Old.md ]] here\n", "see [[ New.md ]] here\n"),
    ):
        rewritten, count = markup.retarget_wikilinks(before, old_path="Old.md", new_path="New.md", path_index=index)
        assert (rewritten, count) == (after, 1), before
        assert ("<table" in render_page_html(before, ["Old.md"])) == (
            "<table" in render_page_html(rewritten, ["New.md"])
        ), rewritten


def test_a_move_applies_the_escape_rule_to_the_new_name_and_not_only_to_the_old():
    """The sibling of the test above, and the half it did not cover.

    Writing the author's own escape BACK (the `trail` remainder) is one
    thing; applying the rule to the name being written IN is another, and
    for one round `retarget_wikilinks()` did only the first. A page name may
    end in a backslash -- `_WIKILINK_HOSTILE_CHARS` is `"#|[]"` and
    `_normalize_rel_path()` rejects only control characters, so
    `LocalFileStorage.write_page("New\\\\.md", ...)` succeeds (measured) --
    and then `shortest_link_target()` returns `New\\\\`. Dropped verbatim in
    front of a display pipe that is the destination's LAST character, it
    became the escape: `[[Old|shown]]` -> `[[New\\\\|shown]]`, which
    `link_parts()` reads as the page `New`. Measured end to end through the
    real `move_page(..., rewrite_links=True)`: the cell rendered
    `href="/wiki/New" class="wikilink wikilink-new"` -- a red link to a
    page that does not exist, beside the real one it was supposed to follow.

    The escape a move must not lose and the escape a move must ADD are the
    same rule read from the two ends, so both are pinned here against
    `link_parts()` itself rather than against a literal string.

    **The residual, measured, because this fix has a cost and the bug did
    not appear to.** `link_parts()` removes EXACTLY ONE backslash, and
    mistune escapes a pipe on an ODD run -- so a name whose last characters
    are an odd number of backslashes can never sit in front of an ESCAPED
    pipe: the run that spells the name is one short of odd by construction.
    `[[Old\\|shown]]` in a table cell therefore becomes `[[New\\\\|shown]]`,
    which addresses `New\\` correctly but leaves a live pipe in the row.
    """
    new_path = "New\\.md"
    index = build_target_index(["Old.md", new_path])

    for before, target_after in (
        # The target abuts the pipe: the new name has to arrive doubled.
        ("[[Old|shown]]", "New\\"),
        ("[[Old.md|shown]]", "New\\.md"),
        ("| c |\n|---|\n| [[Old|shown]] |\n", "New\\"),
        # A heading abuts the pipe instead, so the target group does not --
        # nothing is doubled and nothing is eaten.
        ("[[Old#H|shown]]", "New\\"),
        # No display group at all: a trailing backslash is just a character.
        ("[[Old]]", "New\\"),
        ("see [[ Old ]] here\n", "New\\"),
        # The author's own escape is still written back, and now meets a
        # destination that ends in a backslash of its own.
        ("[[Old\\|shown]]", "New\\"),
    ):
        rewritten, count = markup.retarget_wikilinks(
            before, old_path="Old.md", new_path=new_path, path_index=index, link_index=index
        )
        assert count == 1, before
        links = extract_wikilinks(rewritten)
        assert [link.target for link in links] == [target_after], (before, rewritten)
        assert markup.resolve_target_path(links[0].target, index) == new_path, rewritten

    # ...and the renderer, which decides what the reader clicks, resolves
    # every one of them rather than painting a red link -- including in a
    # cell.
    from moziwiki.render import render_page_html  # noqa: PLC0415

    for before in (
        "| c |\n|---|\n| [[Old|shown]] |\n",
        "| c |\n|---|\n| [[Old]] |\n",
        # A heading abuts the pipe, so the target's backslash is not the one
        # doing the escaping.
        "| c |\n|---|\n| [[Old#H\\|shown]] |\n",
        "| c |\n|---|\n| [[Old\\|shown]] |\n",
    ):
        rewritten, _ = markup.retarget_wikilinks(
            before, old_path="Old.md", new_path=new_path, path_index=index, link_index=index
        )
        html = render_page_html(rewritten, [new_path])
        assert "<table" in html, rewritten
        assert "wikilink-new" not in html, (rewritten, html)


def test_an_escaped_display_pipe_does_not_orphan_the_attachment_it_names():
    """`extract_asset_embed_targets()` is the one extractor whose false
    negative DELETES a file, and it read the raw target group.

    `![[logo.png\\|label]]` came back as `logo.png\\`, which does not end in
    an embeddable extension, so the embed vanished from the set entirely --
    orphan detection then reported a file the page really displays as
    unreferenced. The renderer is the oracle: it dispatches on the
    extension, and it draws the image.
    """
    from moziwiki.render import render_page_html  # noqa: PLC0415

    content = "| c |\n|---|\n| ![[logo.png\\|label]] |\n"
    html = render_page_html(content, [], asset_paths=["attachments/logo.png"])
    assert 'src="/assets/attachments/logo.png"' in html
    assert "<table" in html
    assert markup.extract_asset_embed_targets(content) == {"logo.png"}
    assert [(x.target, x.is_embed) for x in extract_wikilinks(content)] == [("logo.png", True)]
