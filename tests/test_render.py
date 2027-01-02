"""Tests for moziwiki.render: the mistune pipeline (Tier 1 GFM, callouts,
wikilinks/embeds/tags/comments, block references, math) — see
docs/SPEC.md §5.3.
"""

import re
import time
import unicodedata
from urllib.parse import quote, unquote

import pytest

from moziwiki.markup import page_url
from moziwiki.render import render_page_html


def render(md: str, known_paths: list[str] | None = None, asset_paths: list[str] | None = None) -> str:
    return render_page_html(md, known_paths or [], asset_paths=asset_paths)


# -- Tier 1: GFM basics via mistune's built-in plugins -----------------------


def test_strikethrough_and_highlight():
    html = render("~~gone~~ and ==kept==")
    assert "<del>gone</del>" in html
    assert "<mark>kept</mark>" in html


def test_task_list():
    html = render("- [ ] todo\n- [x] done\n")
    assert 'type="checkbox" disabled/>' in html
    assert "checked" in html


def test_table():
    html = render("| a | b |\n|---|---|\n| 1 | 2 |\n")
    assert "<table>" in html
    assert "<td>1</td>" in html


def test_table_inside_blockquote():
    # Regression test for a confirmed round-7 audit finding: bare "table"
    # (in _GFM_PLUGINS) only handles a table as a top-level block --
    # table_in_quote/table_in_list weren't registered (unlike
    # math_in_quote/math_in_list, registered for the analogous math case),
    # so a table inside a blockquote silently rendered as literal
    # "| a | b |" text instead of an actual <table>.
    html = render("> | a | b |\n> |---|---|\n> | 1 | 2 |\n")
    assert "<table>" in html
    assert "<td>1</td>" in html


def test_table_inside_list_item():
    html = render("- item\n  | a | b |\n  |---|---|\n  | 1 | 2 |\n")
    assert "<table>" in html
    assert "<td>1</td>" in html


def test_table_inside_callout():
    # Same root cause as test_table_inside_blockquote -- callout.py's
    # parse_callout parses a callout body using block.block_quote_rules,
    # the same rule list table_in_quote extends, so this was broken by the
    # identical missing-plugin bug (callout.py's own comment even cites
    # table_in_quote/table_in_list as the pattern its block_quote_rules
    # insertion mirrors, yet those two plugins were never actually
    # registered -- the analogy didn't hold until this fix).
    html = render("> [!note] T\n> | a | b |\n> |---|---|\n> | 1 | 2 |\n")
    assert "<table>" in html
    assert "<td>1</td>" in html


def test_an_unescaped_display_pipe_keeps_both_the_table_and_the_link():
    html = render("| Col |\n|---|\n| [[Page|Display]] |\n", known_paths=["Page.md"])
    assert '<td><a class="wikilink" href="/wiki/Page">Display</a></td>' in html


@pytest.mark.parametrize(
    ("link", "href", "label"),
    [
        ("[text](Decision-Log)", "/wiki/Decision-Log", "text"),
        ("[text](Decision-Log.md)", "/wiki/Decision-Log", "text"),
        ("[text](./Decision-Log)", "/wiki/Decision-Log", "text"),
        ("[text](Decision%20Log#My-Heading)", "/wiki/Decision-Log#my-heading", "text"),
        ("[text](결정-로그)", "/wiki/" + quote("결정-로그"), "text"),
        ("[text][ref]\n\n[ref]: Decision-Log", "/wiki/Decision-Log", "text"),
        ("[[Decision Log]]", "/wiki/Decision-Log", "Decision Log"),
        ("[[some text|Decision-Log]]", "/wiki/Decision-Log", "some text"),
        ("[[Decision-Log|Home]]", "/wiki/Decision-Log", "Home"),  # both exist: Obsidian order
    ],
)
def test_github_wiki_links_open_the_page(link: str, href: str, label: str):
    html = render(link, known_paths=["Home.md", "Decision-Log.md", "결정-로그.md"])
    assert f'<a class="wikilink" href="{href}">{label}</a>' in html


@pytest.mark.parametrize("path", ["a/edit.md", "a/history.md", "a/versions/1.0.md", "a/versions/0123abc.md", "a.md.md"])
def test_a_page_whose_short_url_means_something_else_keeps_md(path: str):
    assert page_url(path) == f"/wiki/{path}"


def test_a_github_wiki_link_to_a_missing_page_is_red():
    assert 'class="wikilink wikilink-new" href="/wiki/Nope"' in render("[x](Nope)", known_paths=["Home.md"])


@pytest.mark.parametrize(
    "dest", ["https://e.com/Home", "mailto:a@b.c", "/wiki/Home", "#h", "../issues", "src/a.py", "Home?raw=1", "b.md"]
)
def test_a_destination_that_is_not_a_wiki_page_is_left_alone(dest: str):
    # `b.md` names two pages, so it stays relative to the current folder.
    assert f'<a href="{dest}">x</a>' in render(f"[x]({dest})", known_paths=["Home.md", "b.md", "a/b.md"])


def test_a_relative_markdown_image_shows_the_attachment():
    html = render("![a](images/x.png) [f](images/x.png)", asset_paths=["images/x.png"])
    assert '<img src="/assets/images/x.png"' in html
    assert '<a href="/assets/images/x.png">' in html


def test_the_escaped_form_of_that_pipe_keeps_both_the_table_and_the_link():
    """The other half, and the round-53 fix: `\\|` is GFM's escape for a
    content pipe, and the wikilink rule was the one inline construct in this
    pipeline that ignored it.

    The escape kept the table alive even before the fix -- mistune's
    `_is_escaped_pipe()` is a block-level odd-backslash count and never
    consulted this plugin -- so the symptom was never a broken table. It was
    a broken TARGET: the backslash the author wrote for the block parser
    stayed inside the inline match and became part of the page name, the
    heading, the block id or the attachment filename. All four are one
    reader, `markup.link_parts()`; see its docstring.
    """

    def cell(link: str) -> str:
        return "| Col |\n|---|\n| " + link + " |\n"

    linked = render(cell(r"[[Page\|Display]]"), known_paths=["Page.md"])
    assert "<table>" in linked
    assert '<a class="wikilink" href="/wiki/Page">Display</a>' in linked

    anchored = render(cell(r"[[Page#The Section\|Display]]"), known_paths=["Page.md"])
    assert "<table>" in anchored
    assert 'href="/wiki/Page#the-section"' in anchored

    block = render(cell(r"[[Page#^blk\|Display]]"), known_paths=["Page.md"])
    assert "<table>" in block
    assert 'href="/wiki/Page#blk"' in block

    embedded = render(
        cell(r"![[logo.png\|Caption]]"),
        known_paths=["Page.md"],
        asset_paths=["attachments/logo.png"],
    )
    assert "<table>" in embedded
    assert 'src="/assets/attachments/logo.png"' in embedded
    assert 'alt="Caption"' in embedded

    # A same-note anchor takes the same escape: nothing but the heading
    # group is there to hold it. Asserted as a ROUND TRIP against the id
    # `_make_heading_id_hook` really mints, because an anchor that merely
    # looks plausible is the failure mode this whole class has (the
    # `#^blk\\` case above was blue, resolved and pointed at nothing).
    same_note = render("## The Section\n\n" + cell(r"[[#The Section\|Display]]"))
    assert "<table>" in same_note
    assert '<h2 id="the-section">The Section</h2>' in same_note
    assert '<a class="wikilink" href="#the-section">Display</a>' in same_note

    # ...and outside a table nothing about the link changed except that the
    # backslash is gone, which is what makes the extractor and the renderer
    # able to agree in both places.
    assert 'href="/wiki/Page"' in render("see " + r"[[Page\|Display]]" + " here\n", known_paths=["Page.md"])


def test_footnote():
    html = render("Body[^1]\n\n[^1]: note text\n")
    assert "footnote" in html


# -- heading IDs (used by [[Page#Heading]] anchors) --------------------------


def test_heading_gets_slug_id():
    html = render("## My Section Title")
    assert 'id="my-section-title"' in html


def test_duplicate_headings_get_unique_ids():
    html = render("## Same\n\n## Same\n")
    assert 'id="same"' in html
    # `markup.unique_id`'s dedup suffix (the `used_ids` set it dedupes
    # against is shared with blockref) -- NOT mistune's `add_toc_hook`, which
    # this pipeline never registers and which does no deduping of its own for
    # a custom `heading_id` callback anyway. See render.py's
    # `_make_heading_id_fn` docstring.
    assert "same_1" in html


# -- callouts (Tier 2.5) ------------------------------------------------------


def test_basic_callout():
    html = render("> [!note] A title\n> body text\n")
    assert 'class="callout callout-note"' in html
    assert '<div class="callout-title">A title</div>' in html
    assert "body text" in html


def test_callout_default_title_from_type_when_no_title_given():
    html = render("> [!warning]\n> content\n")
    assert "Warning" in html


def test_callout_default_label_does_not_mid_word_capitalize_after_a_digit():
    # Regression test for a confirmed round-13 audit finding: the
    # type-derived fallback label used Python's str.title(), which
    # capitalizes the first letter following ANY non-alphabetic
    # character -- including a digit, not just whitespace/punctuation
    # word breaks -- so an unknown callout type with a digit immediately
    # followed by a letter (CALLOUT_MARKER's [\w-]* type-body class
    # allows this, e.g. a version/iteration marker) rendered as a
    # garbled "V2Beta" instead of "V2beta".
    html = render("> [!v2beta]\n> body\n", known_paths=[])
    assert '<div class="callout-title">V2beta</div>' in html
    assert "V2Beta" not in html


def test_callout_default_label_multi_word_capitalization_still_works():
    # Regression guard: the fix above must not break the case it's
    # actually meant to handle -- capitalizing each hyphen/underscore-
    # separated word's first letter.
    html = render("> [!my-fancy_type]\n> body\n", known_paths=[])
    assert '<div class="callout-title">My Fancy Type</div>' in html


def test_callout_foldable_uses_details_summary_no_js():
    html = render("> [!tip]+ Open by default\n> content\n")
    assert "<details" in html
    assert " open" in html
    html2 = render("> [!tip]- Closed by default\n> content\n")
    assert "<details" in html2 and " open" not in html2.split("<details", 1)[1].split(">", 1)[0]


def test_callout_unknown_type_falls_back_to_note_style():
    html = render("> [!totallymadeupthing] Odd\n> content\n")
    assert "callout-note" in html
    assert "Odd" in html  # but the given title text is still shown verbatim


def test_callout_type_starting_with_non_ascii_letter_is_recognized():
    # Regression test for a confirmed round-10 audit finding: CALLOUT_MARKER
    # and _CALLOUT_HEAD_RE both restricted the callout type's *first*
    # character to [A-Za-z], so a type starting with a non-ASCII letter
    # (e.g. Korean) wasn't recognized as a callout at ALL -- not even the
    # "unknown type -> note fallback" case above -- it fell straight
    # through to a bare blockquote with the literal "[!노트]" marker
    # leaking into the rendered page. Same bug class, same fix, already
    # applied elsewhere in this codebase to markup.py's _TAG_RE (#버그) and
    # blockref.py's _BLOCK_ID_RE (^버그), for the same reason: this wiki's
    # actual content is Korean.
    html = render("> [!노트] 한글 콜아웃\n> 본문\n")
    assert "callout-note" in html
    assert "한글 콜아웃" in html
    assert "[!노트]" not in html  # marker consumed, not leaked as literal text


def test_callout_type_with_non_ascii_letter_mid_type_already_worked():
    # Regression guard: only the *first* character was ever broken --
    # pinning the already-working case so a future change to the fix
    # above can't accidentally break it.
    html = render("> [!bug한글] Title\n> content\n")
    assert "callout-note" in html  # unrecognized type -> note-style fallback, same as an ASCII unknown type
    assert "[!bug한글]" not in html


def test_callout_type_ending_in_nfd_combining_mark_is_recognized():
    # Regression test for a confirmed major round-21 audit finding:
    # CALLOUT_MARKER/_CALLOUT_HEAD_RE's type-body character class was
    # `[\w-]*` -- `\w` doesn't match a Unicode combining mark at all, so a
    # type ending in an NFD-decomposed accented character (e.g. "cafe"
    # with the final letter as a base letter + a separate combining acute
    # accent) made the WHOLE marker regex fail to match (the required
    # trailing `]` could never be reached), not just truncate -- the
    # entire callout fell back to a plain blockquote with the raw,
    # unrendered "[!...] Title" marker leaked as literal page content.
    nfd = unicodedata.normalize("NFD", "café")
    nfc = unicodedata.normalize("NFC", "café")
    assert nfd != nfc  # sanity

    html = render(f"> [!{nfd}] Title\n> body\n")
    # "café" (in any composition) isn't a _KNOWN_TYPES entry, so this
    # correctly falls back to the generic note style -- same as any other
    # unrecognized-but-successfully-PARSED type (see
    # test_callout_type_with_non_ascii_letter_mid_type_already_worked's
    # identical assertion shape). The actual regression this test guards
    # against is the marker being recognized as a callout AT ALL: before
    # this fix, CALLOUT_MARKER didn't match, so parse_callout() was never
    # even called, and this rendered as a bare <blockquote> with the raw
    # "[!café] Title" text leaked into the page instead.
    assert "callout-note" in html
    assert "<blockquote>" not in html
    assert "[!" not in html  # marker consumed, not leaked as literal text


def test_callout_type_with_a_non_latin_combining_mark_is_recognized():
    # Regression test for a confirmed minor round-25 audit finding:
    # round 21's fix only added `̀-ͯ` (the Combining Diacritical
    # Marks block -- combining marks used with Latin/Greek/Cyrillic base
    # letters) to CALLOUT_MARKER/_CALLOUT_HEAD_RE's type-body character
    # class -- a combining mark from a DIFFERENT Unicode block (Devanagari
    # matras, Thai vowel/tone marks, Arabic Tashkeel, Hebrew nikud, etc.)
    # still made the whole marker regex fail to match, the exact same
    # failure mode round 21 supposedly already fixed, just for scripts
    # that range never covered. Devanagari "का" (base क + combining vowel
    # sign U+093E, category Mc) used here as a concrete, real example.
    devanagari = "का"  # क + U+093E COMBINING DEVANAGARI VOWEL SIGN AA
    html = render(f"> [!{devanagari}] Title\n> body\n")
    assert "callout-note" in html
    assert "<blockquote>" not in html
    assert "[!" not in html  # marker consumed, not leaked as literal text


def test_callout_title_of_only_ideographic_space_is_preserved_not_falsely_empty():
    # Regression test for a confirmed round-11 audit finding: the title was
    # trimmed with a bare `.strip()`, which treats every Unicode
    # category-Zs space (not just ASCII whitespace) as blank -- so a title
    # consisting of exactly one such character (e.g. U+3000 IDEOGRAPHIC
    # SPACE, real content someone could type, not a contrived input) was
    # silently reduced to "", triggering the type-derived fallback label
    # instead of showing (blank as it visually is) what the author actually
    # wrote. Same bug class, same fix, already applied one file over in
    # round 9 to blockref.py's BlockRefHTMLRenderer.paragraph().
    html = render("> [!note] 　\n> content\n")
    assert '<div class="callout-title">　</div>' in html


def test_callout_nested_inline_markdown_in_body():
    html = render("> [!note]\n> This has *emphasis* and **bold**.\n")
    assert "<em>emphasis</em>" in html
    assert "<strong>bold</strong>" in html


def test_callout_title_is_escaped_not_markdown_rendered():
    html = render("> [!note] <script>alert(1)</script>\n> body\n")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_plain_blockquote_still_renders_normally():
    html = render("> just a quote\n> more\n")
    assert "<blockquote>" in html
    assert "callout" not in html


def test_callout_inside_a_list_item():
    html = render("- item\n  > [!note]\n  > nested\n")
    assert "callout" in html


def test_callout_directly_after_a_list_is_not_swallowed_as_plain_blockquote():
    # Regression test: mistune's list parser decides whether a following
    # line can interrupt list-item lazy-continuation via a private,
    # hardcoded rule-name list (list_parser._get_list_break_rules) that
    # isn't derived from block.rules and has no plugin extension point.
    # "callout" wasn't in it, so a callout's marker line -- which also
    # matches mistune's own bare block_quote pattern -- got dispatched
    # straight to the built-in blockquote parser instead of ours, even
    # across a blank line separating it from the list. See callout.py's
    # _patch_list_break_rules() docstring for the full mechanism.
    html = render("- item one\n- item two\n\n> [!warning] Careful\n> body\n")
    assert 'class="callout callout-warning"' in html
    assert "[!warning]" not in html  # literal marker text leaking = the bug


def test_callout_marker_with_tab_after_blockquote_marker_does_not_crash():
    # Regression test: mistune's own extract_block_quote() reconstructs the
    # marker line through tab-expansion + a single-space trim, which for a
    # literal tab here (a plausible thing to type) used to leave residual
    # leading spaces that _CALLOUT_HEAD_RE couldn't match, tripping an
    # unhandled AssertionError (-> HTTP 500 in the view route).
    html = render(">\t[!note] Title\n> body\n")
    assert 'class="callout callout-note"' in html
    assert "body" in html


# -- wikilinks / embeds / tags / comments (Tier 2) ----------------------------


def test_wikilink_resolves_to_known_page():
    html = render("[[hello]]", known_paths=["notes/hello.md"])
    assert 'href="/wiki/notes/hello"' in html
    assert 'class="wikilink"' in html


def test_wikilink_display_text():
    html = render("[[hello|Say Hi]]", known_paths=["hello.md"])
    assert ">Say Hi<" in html


def test_wikilink_unresolved_gets_new_class():
    html = render("[[nope]]", known_paths=[])
    assert "wikilink-new" in html


def test_wikilink_unresolved_target_with_explicit_md_suffix_does_not_double_extension():
    # Regression test for a round-4 audit finding: the unresolved-link href
    # used to unconditionally append ".md" (`f"/wiki/{quote(target)}.md"`),
    # so a target the author already wrote WITH the extension --
    # [[Missing.md]] -- got a double "Missing.md.md" href. Following that
    # link and saving would create the page at the wrong path, one
    # resolve_target_path() would never again match for the literal
    # [[Missing.md]] wikilink (it normalizes its own lookup filename the
    # same "already ends in .md? don't re-append" way markup.py always has).
    html = render("[[Missing.md]]", known_paths=[])
    assert 'href="/wiki/Missing"' in html
    assert "Missing.md.md" not in html


def test_wikilink_unresolved_href_nfc_normalizes_across_compositions():
    # Regression test for a confirmed major round-22 audit finding:
    # unresolved_page_href() only delegated to normalize_wikilink_target()
    # (which just fixes up the trailing ".md", never touching Unicode
    # composition) -- so two [[PageName]] references to a not-yet-created
    # page, typed in different (but visually identical) Unicode
    # compositions, got two DIFFERENT hrefs. Worse than cosmetic: saving
    # "Create this page" from each would silently fork one intended page
    # into two.
    nfc = unicodedata.normalize("NFC", "새페이지")
    nfd = unicodedata.normalize("NFD", "새페이지")
    assert nfc != nfd  # sanity

    # Only the href needs to match -- the rendered LABEL text legitimately
    # keeps whatever composition the author actually typed (this class
    # deliberately never silently rewrites visible content), same as
    # test_image_embed_src_nfc_normalizes_across_compositions's own
    # `alt` text below.
    nfc_href = re.search(r'href="([^"]*)"', render(f"[[{nfc}]]", known_paths=[])).group(1)
    nfd_href = re.search(r'href="([^"]*)"', render(f"[[{nfd}]]", known_paths=[])).group(1)
    assert nfc_href == nfd_href


def test_wikilink_heading_anchor_matches_real_heading_slug():
    known = ["target.md"]
    link_html = render("[[target#My Section]]", known_paths=known)
    heading_html = render("## My Section", known_paths=known)
    assert "#my-section" in link_html
    assert 'id="my-section"' in heading_html


def test_wikilink_heading_anchor_nfc_normalizes_across_compositions():
    # Regression test for a confirmed major round-22 audit finding:
    # slugify_heading() -- the single source of truth for BOTH a
    # heading's real `id` AND a [[Page#Heading]] link's computed
    # #fragment -- never NFC-normalized its input. `\w` (used by
    # _SLUG_NONWORD_RE to strip non-word characters) doesn't match a
    # Unicode combining mark at all, so an NFD-decomposed heading had its
    # diacritic silently DELETED ("café" -> "cafe") while the identical
    # visible text typed in NFC form survived unchanged -- so a heading
    # and a link to it, typed in different compositions, computed two
    # different, mismatching fragments with no error anywhere.
    nfd_heading = unicodedata.normalize("NFD", "café")
    nfc_in_link = unicodedata.normalize("NFC", "café")
    assert nfd_heading != nfc_in_link  # sanity

    heading_html = render(f"## {nfd_heading}", known_paths=["page.md"])
    link_html = render(f"[[page#{nfc_in_link}]]", known_paths=["page.md"])
    assert 'id="café"' in heading_html
    assert 'href="/wiki/page#caf%C3%A9"' in link_html


def test_two_headings_differing_only_by_non_precomposable_marks_get_distinct_slugs():
    # Regression test for a confirmed major round-27 audit finding: round
    # 22's NFC-normalization fix (see the test above) only recovers marks
    # NFC can actually FOLD into a precomposed base letter -- true for many
    # Latin/Greek/Cyrillic accents, but categorically false for Thai vowel/
    # tone marks, Hebrew nikud, Arabic tashkeel, and Devanagari vowel
    # signs, which are ALWAYS separate, non-precomposable combining
    # codepoints no matter what. _SLUG_NONWORD_RE used to silently DELETE
    # those marks outright -- so two headings differing ONLY by such a
    # mark (genuinely different, meaningful Thai words here: กา "crow" vs
    # ก่า, a tone-marked variant) collapsed to the identical slug "กา".
    # unique_id() disambiguated the second heading's `id` with a "_1"
    # suffix, but a [[Page#SecondHeading]] link recomputes its fragment
    # independently via slugify_heading() with no knowledge of that
    # suffix -- so it always silently landed on the FIRST, wrong heading.
    first = "กา"
    second = "ก่า"  # first + a combining tone mark (U+0301-class, non-precomposable in Thai)
    assert first != second  # sanity: genuinely different text

    html = render(
        f"## {first}\n\nFirst heading.\n\n## {second}\n\nSecond, different heading.\n\nSee [[Page#{second}]].\n",
        known_paths=["Page.md"],
    )
    assert f'id="{first}">' in html  # first heading keeps its own, unsuffixed slug
    assert f'id="{second}">' in html  # second heading gets its OWN slug, not "..._1"
    # The link's href fragment must decode to the SECOND heading's slug --
    # not the first one, which is what the pre-fix bug silently produced.
    href = re.search(r'href="([^"]*)"', html).group(1)
    assert unquote(href.split("#", 1)[1]) == second


def test_image_embed_renders_img_tag():
    html = render("![[photo.png]]")
    assert '<img class="wiki-embed-image" src="/assets/photo.png"' in html


def test_image_embed_src_nfc_normalizes_across_compositions():
    # Regression test for a confirmed major round-22 audit finding:
    # render_embed()'s image branch built `src` from the raw,
    # un-normalized wikilink target -- so two ![[café.png]] embeds of
    # "the same" image, typed in different Unicode compositions, produced
    # two different <img src> URLs (only one of which could ever match a
    # real on-disk file on a composition-sensitive filesystem).
    nfc = unicodedata.normalize("NFC", "café.png")
    nfd = unicodedata.normalize("NFD", "café.png")
    assert nfc != nfd  # sanity

    # Only `src` needs to match -- `alt` legitimately keeps whatever
    # composition the author actually typed (this class deliberately
    # never silently rewrites visible content).
    nfc_src = re.search(r'src="([^"]*)"', render(f"![[{nfc}]]")).group(1)
    nfd_src = re.search(r'src="([^"]*)"', render(f"![[{nfd}]]")).group(1)
    assert nfc_src == nfd_src == "/assets/caf%C3%A9.png"


# -- attachment embeds resolve against the Vault (SPEC §4.10 D1/D2/D4) ----


def test_image_embed_resolves_a_subfolder_attachment_from_its_bare_name():
    """The reason D2 exists at all. D1 puts attachments under
    `attachments/`, Obsidian's default link style is "shortest path when
    possible", so the file on disk is `attachments/diagram.png` while the
    text everyone writes is `![[diagram.png]]`. Built literally, that src
    404s on the web while the picture shows fine in Obsidian."""
    html = render("![[diagram.png]]", asset_paths=["attachments/diagram.png"])
    assert '<img class="wiki-embed-image" src="/assets/attachments/diagram.png"' in html


def test_image_embed_prefers_an_exact_path_match_over_a_suffix_match():
    """One file's full path can be another's suffix, so a target that spells
    a path out in full must name that file rather than merely ending a deeper
    one -- the same rule `resolve_target_path()` needed once suffixes were
    indexed."""
    assets = ["notes/logo.png", "deep/notes/logo.png"]
    src = re.search(r'src="([^"]*)"', render("![[notes/logo.png]]", asset_paths=assets)).group(1)
    assert src == "/assets/notes/logo.png"


def test_image_embed_refuses_an_ambiguous_basename_rather_than_guessing():
    """D4, and the one place attachments deliberately diverge from pages.
    Pages settle a tie with `min()`; an attachment must not, because picking
    wrong produces a picture that is silently the wrong picture -- no red
    link, nothing for check_links to say. Falling back to the literal path
    yields a broken image instead, which is wrong in a way somebody notices."""
    assets = ["a/dup.png", "b/dup.png"]
    src = re.search(r'src="([^"]*)"', render("![[dup.png]]", asset_paths=assets)).group(1)
    assert src == "/assets/dup.png"
    assert src not in ("/assets/a/dup.png", "/assets/b/dup.png"), "it must not have picked a side"


def test_image_embed_without_an_asset_list_keeps_the_literal_path():
    """Backward compatibility, and the reason `asset_paths` defaults to None
    rather than an empty list: a caller that cannot enumerate attachments
    (any non-filesystem backend) must render exactly as it did before, not
    resolve everything to nothing."""
    assert '<img class="wiki-embed-image" src="/assets/photo.png"' in render("![[photo.png]]")


def test_image_embed_uses_the_on_disk_composition_once_it_resolves():
    """What resolution buys beyond correct folders. Round 22 could only make
    every spelling produce the SAME url, openly noting it could not make that
    url match a file saved in a different Unicode composition. Now it can --
    so the resolved path is used exactly as it came off the filesystem, and
    NFC-normalizing it here would put back the mismatch just removed."""
    nfd_on_disk = unicodedata.normalize("NFD", "café.png")
    nfc_in_text = unicodedata.normalize("NFC", "café.png")
    assert nfd_on_disk != nfc_in_text  # sanity

    src = re.search(r'src="([^"]*)"', render(f"![[{nfc_in_text}]]", asset_paths=[nfd_on_disk])).group(1)

    assert src == f"/assets/{quote(nfd_on_disk)}"
    assert src != "/assets/caf%C3%A9.png", "the NFC form is what is NOT on disk here"


def test_block_and_inline_image_embeds_agree_on_src():
    """The two embed renderers resolve through one helper on purpose. Two
    copies would mean the same embed rendering differently depending on
    whether it happened to sit on its own line."""
    assets = ["attachments/diagram.png"]
    block = re.search(r'src="([^"]*)"', render("![[diagram.png]]", asset_paths=assets)).group(1)
    inline = re.search(r'src="([^"]*)"', render("text ![[diagram.png]] text", asset_paths=assets)).group(1)
    assert block == inline == "/assets/attachments/diagram.png"


def test_a_transcluded_note_resolves_its_own_image_embeds():
    """An embedded note's pictures are still pictures. The recursive render
    has to carry the attachment list the same way it already carries
    `known_paths`, or an image resolves on the page it lives on and breaks
    everywhere it is transcluded into."""
    from moziwiki.render import embed_context

    pages = {"Target.md": "# Target\n\n![[diagram.png]]\n"}
    html = render_page_html(
        "![[Target]]",
        list(pages),
        embed=embed_context(pages.get),
        asset_paths=["attachments/diagram.png"],
    )
    assert 'class="wiki-embed"' in html  # sanity: it really did transclude
    assert 'src="/assets/attachments/diagram.png"' in html


def test_a_plain_link_to_an_image_name_is_still_a_page_link():
    """Guard on §4.8's deliberate asymmetry: only `![[...]]` treats an image
    extension as an attachment. Without the bang, `[[diagram.png]]` really
    does mean a page called `diagram.png.md`, and resolving it as an
    attachment here would contradict what the reader is shown."""
    html = render("[[diagram.png]]", asset_paths=["attachments/diagram.png"])
    assert "/assets/" not in html
    # The anchor itself, not `"diagram.png.md" in html or "diagram.png" in
    # html` -- found auditing this in round 47: "diagram.png.md" CONTAINS
    # "diagram.png", so that disjunction collapsed to the right-hand side,
    # which the literal-text fallback `<p>[[diagram.png]]</p>` satisfies too.
    # Only the negative half was ever guarded; the page link this test is
    # named for could have been lost silently.
    assert '<a class="wikilink wikilink-new" href="/wiki/diagram.png"' in html


def test_pdf_embed_renders_an_object_with_a_link_fallback():
    """`<object>` rather than `<embed>` specifically so there is fallback
    content: `<embed>` is a void element, so a PDF the browser declines to
    show inline would leave nothing on the page at all -- the silent failure
    the previous step spent its whole effort removing."""
    html = render("![[report.pdf]]", asset_paths=["attachments/report.pdf"])
    assert '<object class="wiki-embed-pdf" data="/assets/attachments/report.pdf" type="application/pdf">' in html
    assert '<a href="/assets/attachments/report.pdf">report.pdf</a></object>' in html


def test_video_and_audio_embeds_render_players_carrying_the_label():
    """Pins the markup for a recording that RESOLVES. The label in the child
    position is fallback for a UA that does not support the element, never
    for a source that fails to load -- so it is not what a reader sees when
    the file is gone. An earlier version of this test was named as though it
    proved otherwise while only ever inspecting the HTML string.

    What a reader sees when it IS gone is the notice tested below; this test
    stays about the player so the two cases cannot drift into one."""
    video = render("![[clip.mp4]]", asset_paths=["clip.mp4"])
    assert (
        '<video class="wiki-embed-video" src="/assets/clip.mp4" controls preload="metadata">clip.mp4</video>' in video
    )

    audio = render("![[talk.mp3]]", asset_paths=["talk.mp3"])
    assert (
        '<audio class="wiki-embed-audio" src="/assets/talk.mp3" controls preload="metadata">talk.mp3</audio>' in audio
    )


def test_an_attachment_embed_uses_its_display_text_as_the_fallback():
    html = render("![[clip.mp4|The demo recording]]", asset_paths=["clip.mp4"])
    assert ">The demo recording</video>" in html


def test_an_unresolvable_recording_renders_a_notice_instead_of_an_empty_player():
    """The one embed kind that used to fail invisibly. `<img>` shows `alt`
    and `<object>` shows its child link, but a `<video>`/`<audio>` whose
    source 404s is an empty box -- so with an authoritative index saying the
    file is not there, the renderer says so in words instead."""
    video = render("![[gone.mp4]]", asset_paths=[])
    assert '<span class="wiki-embed-missing">No such attachment: gone.mp4</span>' in video
    assert "<video" not in video

    audio = render("![[gone.mp3]]", asset_paths=["other.mp3"])
    assert '<span class="wiki-embed-missing">No such attachment: gone.mp3</span>' in audio
    assert "<audio" not in audio


def test_an_ambiguous_recording_says_ambiguous_not_missing():
    """D4 makes the renderer refuse to choose between two same-named
    attachments, so the embed really is broken -- but the file is not
    missing, it is doubled. Calling that "No such attachment" would send a
    reader hunting for something sitting right there in the Vault."""
    html = render("![[dup.mp4]]", asset_paths=["a/dup.mp4", "b/dup.mp4"])
    assert '<span class="wiki-embed-missing">Ambiguous attachment name: dup.mp4</span>' in html
    assert "<video" not in html


def test_a_recording_says_nothing_when_attachments_could_not_be_listed():
    """`asset_paths=None` is "this backend cannot enumerate attachments",
    which is not evidence that anything is missing -- step 2 of SPEC section
    4.10 keeps that apart from "this Vault has none" precisely so a check
    like this cannot confuse them. Accusing every embed on such a backend of
    being broken is worse than the silence it replaces."""
    html = render("![[clip.mp4]]")
    assert '<video class="wiki-embed-video" src="/assets/clip.mp4"' in html
    assert "wiki-embed-missing" not in html


def test_images_and_pdfs_keep_the_literal_path_when_unresolved():
    """The reversal is narrow on purpose: these two already degrade where a
    reader can see it, so step 2's literal-path rule still governs them."""
    image = render("![[gone.png]]", asset_paths=[])
    assert '<img class="wiki-embed-image" src="/assets/gone.png"' in image
    assert "wiki-embed-missing" not in image

    pdf = render("![[gone.pdf]]", asset_paths=[])
    assert '<object class="wiki-embed-pdf" data="/assets/gone.pdf"' in pdf
    assert "wiki-embed-missing" not in pdf


def test_the_unresolved_recording_notice_is_inline_safe_in_both_renderers():
    """One helper serves both embed renderers, and the block one wraps what
    it gets in `<p>`. A `<div>` there would be a block element inside a
    paragraph, which the parser closes early -- so the notice is a `<span>`
    and both call sites agree on it."""
    block = render("![[gone.mp4]]", asset_paths=[])
    inline = render("see ![[gone.mp4]] here", asset_paths=[])
    assert "<div" not in block
    assert block.count("wiki-embed-missing") == inline.count("wiki-embed-missing") == 1
    assert '<p><span class="wiki-embed-missing">No such attachment: gone.mp4</span></p>' in block


def test_the_unresolved_recording_notice_escapes_its_label():
    """The label reaches `_asset_notice` already escaped, so the danger here
    is the opposite of the usual one: escaping it a second time would render
    the entities visibly. Pins that it is escaped exactly once."""
    html = render("![[gone.mp4|<script>x</script>]]", asset_paths=[])
    assert "<script>" not in html
    assert "&lt;script&gt;x&lt;/script&gt;" in html
    assert "&amp;lt;" not in html


def test_two_spellings_of_one_recording_name_say_ambiguous_on_the_page():
    """End to end for the D4 bypass: two files whose names differ only by
    Unicode normalization used to resolve to whichever came first, so a page
    embedded one of them with nothing saying a choice was made. Refused now,
    and -- because recordings say so since this same change set -- the reader
    sees which kind of broken it is."""
    import unicodedata

    nfc = "vidéo.mp4"
    nfd = unicodedata.normalize("NFD", nfc)
    html = render("![[vidéo.mp4]]", asset_paths=[nfc, nfd])

    assert '<span class="wiki-embed-missing">Ambiguous attachment name: vidéo.mp4</span>' in html
    assert "<video" not in html


def test_a_row_of_the_wrong_width_does_not_lose_the_table():
    """GFM pads a short row. A wide one keeps its surplus in the last cell, so
    no text and no link disappears."""
    html = render("| a | b |\n|---|---|\n| 1 |\n| 1 | 2 | `x || y` |\n| [[P|t]] | [z](P) |\n", known_paths=["P.md"])
    cells = re.findall(r"<td>(.*?)</td>", html)
    link = '<a class="wikilink" href="/wiki/P">{}</a>'
    assert cells == ["1", "", "1", "2 | <code>x || y</code>", link.format("t"), link.format("z")]


def test_a_format_this_app_cannot_show_is_not_embedded():
    """`.zip` has no element to render into, so it stays what it was: a note
    embed of a page that does not exist. Widening the renderer past what it
    can actually display would put a player on the page for a file
    `/assets/*` correctly refuses to serve."""
    html = render("![[archive.zip]]")
    assert "<object" not in html
    assert "<video" not in html
    assert "/assets/archive.zip" not in html


def test_block_and_inline_pdf_embeds_agree_on_the_element():
    """Same property as the image case: the two renderers dispatch through
    one helper, so an embed cannot mean different things depending on whether
    it sat on its own line."""
    assets = ["report.pdf"]
    block = render("![[report.pdf]]", asset_paths=assets)
    inline = render("see ![[report.pdf]] here", asset_paths=assets)
    assert 'type="application/pdf"' in block
    assert 'type="application/pdf"' in inline
    assert block.count("<object") == inline.count("<object") == 1


def test_note_embed_renders_inline_link_not_block_div():
    html = render("Text ![[other]] more text", known_paths=["other.md"])
    assert "<span" in html
    assert "<div" not in html  # must not nest a block element inside <p>


def test_note_embed_unresolved_target_with_explicit_md_suffix_does_not_double_extension():
    # Same bug/fix as test_wikilink_unresolved_target_with_explicit_md_suffix_
    # does_not_double_extension above, in the embed renderer's own fallback
    # (render.py's _make_embed_renderer, a separate code path that had the
    # identical unconditional-append bug).
    html = render("![[Missing.md]]", known_paths=[])
    assert 'href="/wiki/Missing"' in html
    assert "Missing.md.md" not in html


def test_note_embed_with_heading_anchors_to_the_heading_not_the_page_top():
    # Regression test for a confirmed round-12 audit finding: render_embed
    # took the exact same `heading` parameter render_wikilink does, but
    # silently never used it -- `![[Page#Heading]]`/`![[Page#^block-id]]`
    # always linked to the top of the target page, no matter what
    # heading/block was named, with no error and no visual indication a
    # heading was even parsed (the label dropped it too: `display or
    # target` instead of the wikilink renderer's `target#heading`
    # fallback). Both renderers now share one `_heading_fragment` helper.
    known = ["Other.md"]
    embed_html = render("![[Other#Some Heading]]", known_paths=known)
    link_html = render("[[Other#Some Heading]]", known_paths=known)
    assert 'href="/wiki/Other#some-heading"' in embed_html
    assert ">Other#Some Heading<" in embed_html
    assert 'href="/wiki/Other#some-heading"' in link_html


def test_note_embed_with_block_id_anchors_verbatim_not_slugified():
    # Same fix, the block-id ("^id", not a heading) branch specifically --
    # must be used verbatim (no slugify), matching blockref.py's actual
    # assigned id, same as render_wikilink already does.
    html = render("![[Other#^step-1]]", known_paths=["Other.md"])
    assert 'href="/wiki/Other#step-1"' in html


def test_note_embed_heading_fragment_omitted_when_target_is_unresolved():
    # Regression guard: an unresolved embed target has no page to anchor
    # into yet, so it must fall back to unresolved_page_href(target) with
    # no fragment appended at all -- same as render_wikilink's own
    # unresolved case. (The label may still legitimately contain "#" --
    # `target#heading` -- so this checks the href attribute specifically,
    # not the whole rendered HTML.)
    html = render("![[Missing#Some Heading]]", known_paths=[])
    href = re.search(r'href="([^"]*)"', html).group(1)
    assert href == "/wiki/Missing"


def test_tag_renders_as_link():
    html = render("#project")
    assert 'href="/tags/project"' in html


def test_tag_with_non_ascii_first_character_renders_as_link():
    # _TAG_PATTERN's first-char class used to be [A-Za-z] only, so a
    # Korean-only tag rendered as plain unclickable text instead of a
    # <a class="wikitag"> link (found auditing this).
    html = render("#버그")
    assert 'class="wikitag" href="/tags/%EB%B2%84%EA%B7%B8"' in html


def test_tag_with_nfd_decomposed_combining_mark_renders_full_text_no_orphaned_char():
    # Regression test for a confirmed major round-20 audit finding:
    # `_TAG_PATTERN`'s `\w`-based character class doesn't match a Unicode
    # combining mark at all -- only the base letter it attaches to. An
    # NFD-decomposed accented tag used to have its match stop right after
    # the base letter, rendering the truncated tag ("cafe") AND leaking
    # the now-orphaned combining-mark character as bare, unattached text
    # immediately after the rendered `</a>`.
    nfd = unicodedata.normalize("NFD", "café")
    html = render(f"Tag: #{nfd} end.")
    assert 'class="wikitag" href="/tags/caf%C3%A9">#café</a>' in html
    assert "</a>́" not in html  # no orphaned combining accent leaking out after the tag


def test_tag_nfc_normalizes_href_across_compositions():
    # Regression guard: two visually-identical tags in different Unicode
    # compositions must render to the SAME href, not two different ones.
    nfc_html = render(f"#{unicodedata.normalize('NFC', '버그')}")
    nfd_html = render(f"#{unicodedata.normalize('NFD', '버그')}")
    assert nfc_html == nfd_html


def test_tag_with_combining_mark_in_the_middle_renders_the_full_tag():
    # Regression test for a confirmed major round-23 audit finding: the
    # round-20 fix (extend_past_combining_marks()) only handled a
    # combining mark at the very END of a tag -- a combining mark followed
    # by MORE tag characters (e.g. a digit) silently truncated the tag and
    # leaked the remainder as literal, unlinked text right after the
    # rendered </a>. Fixed by baking the combining-mark range directly
    # into _TAG_PATTERN's own character class instead.
    nfd = unicodedata.normalize("NFD", "résumé2024")
    html = render(f"#{nfd} is a real tag")
    assert 'class="wikitag" href="/tags/r%C3%A9sum%C3%A92024">#résumé2024</a>' in html
    assert "sumé2024" not in html.split("</a>", 1)[1]  # nothing real leaked after the tag


def test_tag_with_mid_word_combining_marks_from_a_non_latin_script_renders_the_full_tag():
    # Regression test for a confirmed major round-26 audit finding: round
    # 23's fix (test_tag_with_combining_mark_in_the_middle_renders_the_full_tag
    # above) baked ONLY the narrow Latin/Greek/Cyrillic combining-diacritics
    # range into _TAG_PATTERN -- incomplete for scripts whose combining
    # marks are interspersed throughout a word rather than a single trailing
    # run (Hebrew nikud, Arabic tashkeel, Thai vowel/tone marks, Devanagari
    # matras). _TAG_PATTERN now bakes in the FULL
    # markup.COMBINING_MARK_CHAR_CLASS_RANGES (every Unicode Mn/Mc/Me
    # codepoint), matching callout.py's round-25 fix.
    hebrew = "שָׁלוֹם"  # marks (Mn) interspersed between base letters throughout
    html = render(f"#{hebrew} is a real tag")
    assert f'class="wikitag" href="/tags/{quote(hebrew)}">#{hebrew}</a>' in html
    assert "is a real tag" in html.split("</a>", 1)[1]  # nothing real leaked before "is a real tag"


def test_nested_tag_href_preserves_literal_slash():
    # Regression test for a round-5 audit finding: quote(tag)'s default
    # safe="/" is correct here -- the /tags/{tag:path} route (see
    # routers/views.py's tag_view) is what needed fixing, not this href
    # construction. Pinned separately so a future accidental
    # safe="" change would be caught here too.
    html = render("#project/sub")
    assert 'href="/tags/project/sub"' in html


def test_comment_is_removed():
    html = render("before %%hidden%% after")
    assert "hidden" not in html
    assert "before" in html
    assert "after" in html


def test_multiline_comment_is_removed():
    # Regression test for a round-5 audit finding: _COMMENT_PATTERN's
    # [^\n]*? couldn't cross a newline, so Obsidian's multi-line
    # %%comment%% form (explicitly supported -- docs/SPEC.md §5.3.2 doesn't
    # say single-line-only) leaked its "hidden" text and the literal %%
    # markers straight into the rendered page instead of being stripped.
    html = render("before %%\nhidden\nmultiline\n%%\nafter")
    assert "hidden" not in html
    assert "multiline" not in html
    assert "%%" not in html
    assert "before" in html
    assert "after" in html


def test_comment_only_paragraph_leaves_no_empty_p_tag():
    # Regression test for a confirmed round-8 audit finding: a paragraph
    # whose entire content is a %%comment%% used to still render an empty
    # <p></p>, leaving a stray visible blank gap in the page (the comment
    # plugin removes the *text*, but block-level paragraph parsing already
    # created the wrapping <p> before inline parsing ever runs).
    html = render("# Heading\n\n%%just a comment%%\n\nAfter text.\n")
    assert "<p></p>" not in html
    assert "<h1" in html
    assert "<p>After text.</p>" in html


def test_comment_only_paragraph_with_block_id_still_gets_its_p_tag():
    # Regression guard for the fix above: a block-id marker on an
    # otherwise-comment-only paragraph still needs a home to anchor a
    # [[Page#^anchor]] link to, so THIS case must keep its <p id="...">
    # even though its rendered text content is empty.
    html = render("%%hidden%% ^anchor\n")
    assert '<p id="anchor">' in html


def test_paragraph_containing_only_unicode_whitespace_is_not_suppressed():
    # Regression test for a confirmed round-9 audit finding: the empty-
    # paragraph suppression above (BlockRefHTMLRenderer.paragraph) used a
    # bare `text.strip()`, which strips every Unicode category-Zs space
    # (NBSP U+00A0, IDEOGRAPHIC SPACE U+3000, etc.), not just ASCII
    # whitespace -- so a paragraph consisting of exactly one of those
    # (real, intentionally-typed content; CommonMark's own blank-line rule
    # only covers ASCII whitespace, so mistune legitimately treats this as
    # a genuine paragraph) was silently dropped from the rendered page
    # entirely, with no trace in the DOM, the same as a true comment-only
    # paragraph -- which this fix was never meant to affect.
    html = render("a\n\n\xa0\n\nb")
    assert "<p>a</p>" in html
    assert "<p>\xa0</p>" in html
    assert "<p>b</p>" in html


def test_multiple_comments_on_one_line_leaving_only_a_space_are_still_suppressed():
    # Regression guard for the fix above: the ASCII-only strip must still
    # catch the case it was written for -- two comments on the same line
    # leave a single literal ASCII space between them after both are
    # stripped ("%%a%% %%b%%" -> " "), which is still comment-only content,
    # not real text, and must still be suppressed.
    html = render("%%a%% %%b%%\n")
    assert "<p>" not in html


def test_wikilink_display_of_only_unicode_whitespace_is_preserved():
    # Regression test for a confirmed round-12 audit finding: _parse_wikilink/
    # _parse_embed stripped target/heading/display with a bare `.strip()`,
    # missing the identical Unicode-whitespace-only-content bug already
    # fixed in blockref.py (round 9) and callout.py (round 11). A `display`
    # consisting of exactly one Unicode space (real, intentionally-typed
    # content) was silently reduced to "", which render_wikilink then
    # treats as "no display given", discarding the author's chosen text in
    # favor of the raw target name.
    ideographic_space = "\u3000"
    html = render(f"[[Home|{ideographic_space}]]", known_paths=["Home.md"])
    assert f">{ideographic_space}<" in html
    assert ">Home<" not in html


def test_wikilink_heading_of_only_unicode_whitespace_still_anchors():
    # Same fix, the `heading` group specifically: a heading consisting of
    # exactly one Unicode space used to be silently reduced to "", which
    # skipped the `elif heading:` branch entirely and dropped the `#`
    # fragment from the href -- not just a cosmetic label change, the link
    # stopped navigating to the intended anchor at all.
    html = render("[[Home#\xa0|Some Display]]", known_paths=["Home.md"])
    href = re.search(r'href="([^"]*)"', html).group(1)
    assert href != "/wiki/Home"
    assert href.startswith("/wiki/Home#")


def test_wikilink_with_trailing_empty_display_still_renders_a_link():
    # Regression test for a confirmed minor round-18 audit finding: the
    # display group's character class required "+" (one or more chars),
    # so "[[Page|]]" (a trailing pipe with nothing after it -- e.g. a user
    # selects an alias's text after the "|" and hits delete without also
    # removing the now-empty "|", a common editing action) couldn't match
    # with zero captured content. With nothing left to close the "]]",
    # the WHOLE [[...]] alternative failed to match at that position, so
    # mistune fell through to plain, unrendered "[[Page|]]" text instead
    # of a working link to Page.
    html = render("See the [[Roadmap|]] for details.", known_paths=["Roadmap.md"])
    assert "[[Roadmap|]]" not in html
    assert '<a class="wikilink" href="/wiki/Roadmap">Roadmap</a>' in html


def test_wikilink_with_trailing_empty_heading_still_renders_a_link():
    # Same fix, the heading group specifically: "[[Page#]]" (a trailing
    # hash with nothing after it) had the identical failure shape.
    html = render("Check the [[Budget#]] section.", known_paths=["Budget.md"])
    assert "[[Budget#]]" not in html


def test_wikilink_with_whitespace_only_target_renders_as_literal_text():
    # Regression test for a confirmed minor round-30 audit finding:
    # _WIKILINK_PATTERN's target group deliberately uses "+" (one-or-more),
    # not "*", specifically so a genuinely empty "[[]]" never matches at
    # all -- but a target consisting of NOTHING BUT spaces (e.g.
    # "[[   ]]") still satisfies "+", and _parse_wikilink then stripped it
    # down to an empty string with no fallback guard (unlike heading/
    # display, which do have "if heading"/"if display" checks downstream).
    # The empty target used to flow straight through into an invisible
    # <a></a> (no text, since there's no heading/display either) pointing
    # at the nonsensical href "/wiki/" (normalize_wikilink_target("")
    # unconditionally appends ".md"). Now falls back to plain, literal,
    # rendered text instead of a broken link.
    html = render("See [[   ]] here.")
    assert "<a" not in html
    assert "[[   ]]" in html


def test_embed_with_whitespace_only_target_renders_as_literal_text():
    # Same fix, the embed ("![[...]]") form specifically -- used to
    # produce a wiki-embed-note <span> wrapping an equally invisible,
    # equally bogus-hrefed <a></a>.
    html = render("See ![[   ]] here.")
    assert "<a" not in html
    assert "wiki-embed-note" not in html
    assert "![[   ]]" in html


def test_wikilink_with_whitespace_only_target_but_real_display_still_renders_as_literal_text():
    # Regression guard for the fix above: a present heading/display does
    # NOT rescue a whitespace-only target -- a link fundamentally needs a
    # real target to point somewhere, regardless of what else is given.
    html = render("See [[   |Display Text]] here.")
    assert "<a" not in html
    assert "[[   |Display Text]]" in html


def test_embed_with_trailing_empty_display_still_renders():
    # Same fix, the embed pattern's identical shape.
    html = render("![[Roadmap|]]", known_paths=["Roadmap.md"])
    assert "[[Roadmap|]]" not in html
    assert 'href="/wiki/Roadmap"' in html


def test_backslash_escaped_bang_before_wikilink_still_renders_a_real_link():
    # Regression test for a confirmed major round-20 audit finding:
    # `_WIKILINK_PATTERN`'s `(?<!!)` lookbehind assumed a literal `!`
    # immediately before `[[` in the raw source always means a live,
    # about-to-be-consumed embed marker -- but mistune's own built-in
    # `escape` inline rule (registered ahead of this module's own rules)
    # can consume a `\!` two-character sequence as a literal-`!` escape
    # FIRST, moving the parser's cursor past both characters onto `[[`.
    # At that point `wikiembed` can never match (its pattern needs to
    # start AT the `!`, already consumed) AND the plain `(?<!!)`
    # lookbehind still re-read the raw source text and incorrectly fired
    # too -- so NEITHER rule matched, and the whole `![[Target]]` span the
    # author explicitly escaped specifically to get a normal link fell
    # through as dead, unlinked literal text instead.
    html = render(r"See \![[Target]] for an example.", known_paths=["Target.md"])
    assert '<a class="wikilink" href="/wiki/Target">Target</a>' in html
    assert "[[Target]]" not in html  # not left as dead literal text


def test_unescaped_bang_before_wikilink_still_renders_as_embed():
    # Regression guard for the fix above: a real, unescaped `!` before
    # `[[...]]` must still produce a normal embed, not a plain link.
    html = render("See ![[Target]] for an example.", known_paths=["Target.md"])
    assert "wiki-embed-note" in html
    assert '<a href="/wiki/Target">Target</a>' in html


def test_wikilink_and_tag_not_mangled_inside_fenced_code():
    html = render("```\n[[not a link]]\n#not a tag\n```\n")
    assert "[[not a link]]" in html
    assert "wikilink" not in html
    assert "wikitag" not in html


def test_wikilink_pattern_does_not_catastrophically_backtrack_on_unterminated_brackets():
    # Regression test for a confirmed CRITICAL round-13 audit finding:
    # _WIKILINK_PATTERN/_EMBED_PATTERN's target/heading/display character
    # classes excluded "]"/"|"/"#" but NOT "[", so a long run of
    # unterminated "[[" (no closing "]]" anywhere) made the greedy target
    # group, at every one of the n candidate start positions mistune's
    # inline scanner tries, consume the rest of the string and then
    # backtrack one character at a time hunting for a "]]" that never
    # appears -- O(n) wasted work per start position * O(n) start
    # positions = O(n^2) total. Measured before this fix: ~13.6s for a
    # ~24KB paragraph of "[["*12000. Excluding "[" from `wl_target`/
    # `em_target` makes a non-match at each start position fail immediately
    # instead of only after an O(n) backtrack, restoring O(n) scanning --
    # and that is the group this test exercises. Round 13 applied the
    # exclusion to the heading and display groups too; round 45 took it back
    # off both (they use markup.py's TEMPERED classes now, which do admit a
    # single "["/"]") because a heading carrying bracketed prose is real
    # content in this wiki and neither the extractor nor the renderer matched
    # it -- the reader was shown raw `[[...]]` source. Don't re-apply the
    # blanket exclusion "for consistency"; see markup.WIKILINK_TEXT_HEADING's
    # own comment for why tempering is ReDoS-safe (found auditing this
    # comment in round 47, which still described the round-13 state).
    # A generous 3s ceiling (not a tight bound) is enough
    # to catch a reintroduced O(n^2)/O(n^3) blowup without being a flaky
    # timing assertion on ordinary CI hardware.
    start = time.process_time()
    render_page_html("[[" * 12000 + "x", known_paths=[])
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like the ReDoS regressed"


def test_embed_pattern_does_not_catastrophically_backtrack_on_unterminated_brackets():
    # Same fix, the embed pattern's identical shape (`![[`... instead of
    # `[[`...).
    start = time.process_time()
    render_page_html("![[" * 8000, known_paths=[])
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like the ReDoS regressed"


def test_mistune_inline_fast_trigger_chars_is_not_permanently_disabled():
    # Regression test for a confirmed CRITICAL round-15 audit finding,
    # distinct from the ReDoS fixed above (that was about the regex
    # ENGINE's own backtracking cost; this is about mistune's own
    # optimizer being turned off entirely). mistune's InlineParser computes
    # a set of "fast trigger characters" once per parser instance so its
    # hot parse loop can skip ahead through plain text instead of
    # re-testing every rule at every position. It derives each rule's
    # start character from a hardcoded per-name table, falling back to
    # guessing `pattern[0]` for names it doesn't recognize (ours) -- and
    # the guess returns None whenever that first character is a regex
    # metacharacter, which is exactly what _WIKILINK_PATTERN/_TAG_PATTERN's
    # leading lookbehind assertions ((?<!!)/(?<!\S)) produce. The moment
    # ANY rule returns None, mistune disables the fast path for the WHOLE
    # inline parser, permanently, for every render -- not just adversarial
    # input -- and its own cache can't tell "not computed" from "computed,
    # and it's None", so it re-derives that None from scratch on every
    # single parse-loop iteration instead of once per render. This is a
    # deterministic, non-timing-based check of the actual root cause
    # (render.py's _patch_inline_fast_trigger_chars), more reliable than
    # a wall-clock assertion alone.
    from moziwiki.render import build_markdown

    md = build_markdown([])
    assert md.inline._get_fast_trigger_chars() is not None


def test_ordinary_page_with_wikilinks_and_tags_renders_at_full_speed():
    # Regression guard for the fix above, measuring realistic (non-
    # adversarial) impact: found auditing this in round 15, a normal page
    # containing a few [[wikilinks]]/#tags rendered ~3x slower than
    # necessary with the fast-trigger-chars optimizer disabled, since this
    # project computes markdown fresh on every single page view (no render
    # cache). A generous ceiling, not a tight bound -- this just needs to
    # catch a full regression back to "disabled", not enforce a specific
    # constant factor.
    content = "# Heading\n\n" + "Some **bold** and *italic* text with a [[wikilink]] and a #tag.\n\n" * 100
    start = time.process_time()
    for _ in range(5):
        render_page_html(content, known_paths=["wikilink.md"])
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"5 renders of a ~{len(content)}-char ordinary page took {elapsed:.2f}s"


# -- block references (Tier 3) ------------------------------------------------


def test_block_reference_id_is_stripped_and_assigned():
    html = render("This is an important paragraph. ^myblock\n")
    assert 'id="myblock"' in html
    assert "^myblock" not in html
    assert "This is an important paragraph." in html


def test_block_reference_with_non_ascii_first_character_is_recognized():
    # Regression test for a confirmed round-6 audit finding: _BLOCK_ID_RE's
    # first-char class used to be [A-Za-z0-9] only, so a block-id marker
    # starting with a non-ASCII letter (e.g. Hangul) wasn't recognized as a
    # marker at all -- the literal "^버그" leaked into the rendered
    # paragraph instead of becoming an id, unlike headings/#tags in this
    # same codebase, which already handle a Hangul-only leading character
    # fine (see markup.py's _TAG_RE comment for the earlier, analogous fix).
    html = render("설명 텍스트. ^버그\n")
    assert 'id="버그"' in html
    assert "^버그" not in html


def test_block_reference_ending_in_nfd_combining_mark_is_recognized():
    # Regression test for a confirmed major round-21 audit finding:
    # _BLOCK_ID_RE was anchored `[\w-]*$` -- `\w` doesn't match a Unicode
    # combining mark at all, so a block-id ending in an NFD-decomposed
    # accented character (e.g. "cafe" with the final letter as a base
    # letter + a separate combining acute accent) made the regex unable to
    # ever reach `$` -- not just truncate, the WHOLE match failed, leaving
    # the literal "^..." marker text in the rendered paragraph with no id
    # assigned at all.
    nfd = unicodedata.normalize("NFD", "café")
    nfc = unicodedata.normalize("NFC", "café")
    assert nfd != nfc  # sanity

    html = render(f"Some text ^{nfd}\n")
    # The assigned id is NFC-normalized (round 22 -- see
    # test_block_reference_link_composition_mismatch_still_navigates
    # below for why: it must agree with whatever composition a
    # [[Page#^block-id]] link elsewhere gets NFC-normalized to as well,
    # or the two would silently diverge again for exactly the opposite
    # reason this test originally existed).
    assert f'id="{nfc}"' in html
    assert "^" not in html  # marker consumed, not leaked as literal text


def test_block_reference_with_combining_mark_in_the_middle_is_recognized():
    # Regression test for a confirmed major round-23 audit finding: the
    # round-21 fix only handled a combining mark at the very END of a
    # block-id -- a combining mark followed by MORE identifier characters
    # (e.g. a digit) regressed all the way back to the pre-round-21
    # failure mode: extend_past_combining_marks() advanced past the mark
    # itself but never resumed matching what came after it, so the
    # extended end never reached len(stripped), the whole candidate was
    # rejected, and the literal "^café2" text leaked unrendered with no id
    # assigned at all. Fixed by baking the combining-mark range directly
    # into _BLOCK_ID_RE's own character class instead.
    nfd = unicodedata.normalize("NFD", "café") + "2"
    html = render(f"Some paragraph text ^{nfd}\n")
    assert 'id="café2"' in html
    assert "^" not in html  # marker consumed, not leaked as literal text


def test_block_reference_with_mid_word_marks_from_a_non_latin_script_is_recognized():
    # Regression test for a confirmed major round-26 audit finding: the
    # round-23 fix above only baked the narrow Latin/Greek/Cyrillic
    # combining-diacritics range into _BLOCK_ID_RE -- for scripts whose
    # marks are interspersed throughout a word rather than a single
    # trailing run (Hebrew nikud, Arabic tashkeel, Thai vowel/tone marks,
    # Devanagari matras), the marker's match never reached the true end of
    # the paragraph text no matter how far the old post-hoc extend ran, so
    # the WHOLE marker -- id and all -- silently failed to be recognized,
    # leaking the literal "^..." text into the rendered paragraph.
    # _BLOCK_ID_RE now bakes in the FULL markup.COMBINING_MARK_CHAR_CLASS_RANGES.
    hebrew = "שָׁלוֹם"  # marks (Mn) interspersed between base letters throughout
    html = render(f"Some paragraph text ^{hebrew}\n")
    assert f'id="{hebrew}"' in html
    assert "^" not in html  # marker consumed, not leaked as literal text


def test_block_reference_link_composition_mismatch_still_navigates():
    # Regression test for a confirmed major round-22 audit finding: a
    # paragraph's real ^block-id marker and a [[Page#^block-id]] link
    # referencing it, typed in DIFFERENT (but visually identical) Unicode
    # compositions, used to compute two different, mismatching id/href
    # fragment values -- silently breaking navigation despite both sides
    # displaying the identical text "café" on screen.
    nfd_id = unicodedata.normalize("NFD", "café")
    nfc_id = unicodedata.normalize("NFC", "café")
    assert nfd_id != nfc_id  # sanity

    html = render(f"Some paragraph text. ^{nfd_id}\n\n[[Page#^{nfc_id}]]\n", known_paths=["Page.md"])
    assert f'id="{nfc_id}"' in html
    assert f'href="/wiki/Page#{quote(nfc_id)}"' in html


def test_block_reference_with_multiple_carets_still_only_treats_the_trailing_one_as_a_marker():
    # Regression guard for the fix above: _BLOCK_ID_RE's search loop now
    # iterates every "^word" occurrence (not just the first, unlike a bare
    # non-anchored search would) -- a non-trailing "^" earlier in the text
    # must still be left alone as ordinary literal text, only the one that
    # actually reaches the end of the paragraph counts as a marker.
    html = render("See ^a and remember ^b\n")
    assert 'id="b"' in html
    assert "^a" in html  # untouched, not mistaken for the marker
    assert "^b" not in html


def test_block_reference_wikilink_resolves_to_verbatim_anchor():
    html = render("See [[target#^myblock]].", known_paths=["target.md"])
    assert 'href="/wiki/target#myblock"' in html


def test_duplicate_block_ids_get_deduplicated():
    html = render("First. ^dup\n\nSecond. ^dup\n")
    assert 'id="dup"' in html
    assert 'id="dup_1"' in html


def test_plain_paragraph_has_no_id_leak():
    html = render("Just a normal paragraph, no block id.\n")
    assert "<p>Just a normal paragraph, no block id.</p>" in html
    assert " id=" not in html


def test_block_reference_only_matches_trailing_caret_not_mid_sentence():
    # A caret elsewhere in the text (e.g. exponentiation-looking prose)
    # must not be mistaken for a block-id marker -- only one at the very
    # end of the block counts.
    html = render("x^2 is not a block reference, only a trailing one is. ^realid\n")
    assert 'id="realid"' in html
    assert "x^2 is not a block reference" in html


def test_heading_and_block_reference_ids_do_not_collide():
    # Headings and block-ref paragraphs share the same document-wide id
    # namespace in HTML, so a heading slug and a block-id landing on the
    # same string (here: '## intro' and '^intro') must still dedupe against
    # EACH OTHER, not just within their own kind -- render.py shares one
    # used_ids set between _make_heading_id_fn and blockref() specifically
    # for this. Regression test for a real bug this test caught during
    # development (both were minting id="intro" independently).
    html = render("## intro\n\nSome text. ^intro\n")
    assert html.count('id="intro"') == 1
    assert 'id="intro_1"' in html


def test_heading_wins_id_collision_regardless_of_document_order():
    # The heading claims the bare slug on a collision -- not "whichever
    # comes first in the source" (before_render_hooks run in *registration*
    # order, not document order; render.py registers _make_heading_id_hook
    # before blockref specifically so a [[Page#Heading]] wikilink reliably lands
    # on the actual heading, not a coincidentally-matching block-ref). Both
    # document orderings must produce the identical, heading-wins outcome.
    heading_first = render("## intro\n\nSome text. ^intro\n")
    blockref_first = render("Some text. ^intro\n\n## intro\n")
    for html in (heading_first, blockref_first):
        assert '<h2 id="intro">' in html
        assert '<p id="intro_1">' in html


def test_cross_base_id_collision_does_not_produce_duplicate_ids():
    # Regression test for a real bug: deduping by counting occurrences of
    # each *base* string independently (e.g. "foo" seen twice -> "foo",
    # "foo_1") cannot detect that a literal, explicitly-written id (here
    # "^foo_1") collides with a *different* base's auto-generated suffix.
    # markup.unique_id fixes this by checking the literal candidate string
    # against every id already used, not just against its own base's count.
    html = render("First. ^foo\n\nSecond. ^foo\n\nThird. ^foo_1\n")
    ids = re.findall(r'id="([^"]+)"', html)
    assert len(ids) == len(set(ids)), f"duplicate ids in output: {ids}"
    assert set(ids) == {"foo", "foo_1", "foo_1_1"}


def test_heading_slugifying_to_a_reserved_structural_id_is_suffixed():
    # Regression test for a confirmed MEDIUM round-41 audit finding: a page
    # whose own markdown contains an ordinary, unremarkable heading like
    # "# Main Content" or "## Page Content" used to slugify to the exact
    # SAME literal id ("main-content"/"page-content") as the structural
    # wrapper elements templates.py's page_shell / routers/views.py's
    # view_page always place AROUND content_html ("<main id="main-content">"
    # / "<article id="page-content">") -- render_page_html() has no
    # visibility into that surrounding shell (it only ever sees the page's
    # own body), so nothing previously stopped a heading from claiming an
    # id that was already spoken for one layer up. Two elements sharing one
    # id is invalid HTML5 and, worse, breaks in-page navigation: the
    # structural wrapper always comes first in document order, so
    # #main-content/#page-content fragment navigation (the skip-link, and
    # any [[Page#Main Content]]-style wikilink) always lands on the
    # wrapper, never reaches the heading a reader actually meant.
    #
    # render_page_html() alone can't observe the eventual collision with
    # the surrounding shell (that only exists one layer up, in
    # routers/views.py), so this pins the NARROWER, directly-testable
    # contract render.py itself now guarantees: a heading slugifying to
    # exactly "main-content"/"page-content" gets suffixed, precisely so
    # that when routers/views.py's own static wrapper ids are added
    # around it, the two can never coincide.
    html = render("# Main Content\n\nintro text\n\n## Page Content\n\nmore text\n")
    assert '<h1 id="main-content_1">Main Content</h1>' in html
    assert '<h2 id="page-content_1">Page Content</h2>' in html
    ids = re.findall(r'id="([^"]+)"', html)
    assert "main-content" not in ids
    assert "page-content" not in ids


def test_heading_slugifying_to_a_reserved_structural_id_still_dedupes_normally():
    # Companion to the test above: a page with TWO headings that would
    # both otherwise slugify to "main-content" must still dedupe against
    # EACH OTHER too, not just against the reserved id -- the reservation
    # is just one more entry in the same used_ids set every other
    # heading/block-ref collision already dedupes against.
    html = render("# Main Content\n\n## Main Content\n")
    ids = re.findall(r'id="([^"]+)"', html)
    assert len(ids) == len(set(ids)), f"duplicate ids in output: {ids}"
    assert set(ids) == {"main-content_1", "main-content_2"}


def test_view_page_places_reserved_structural_ids_only_on_the_wrapper_not_a_heading(client):
    # End-to-end regression test using the real page shell (templates.py's
    # page_shell + routers/views.py's view_page), not just render_page_html()
    # in isolation -- confirms the fix actually closes the real, originally-
    # reported collision, not just the narrower render.py-level contract
    # the two tests above pin.
    client.put(
        "/pages/test.md",
        json={"content": "# Main Content\n\nintro\n\n## Page Content\n\nbody\n"},
    )
    resp = client.get("/wiki/test")
    assert resp.status_code == 200
    html = resp.text
    ids = re.findall(r'id="([^"]+)"', html)
    assert len(ids) == len(set(ids)), f"duplicate ids in the full rendered page: {ids}"
    # The wrapper ids are exactly where they've always been...
    assert '<main id="main-content"' in html
    assert '<article id="page-content">' in html
    # ...and the page's own headings landed on distinct, suffixed ids.
    assert 'id="main-content_1"' in html
    assert 'id="page-content_1"' in html


def test_tight_list_item_block_reference_marker_is_not_assigned_an_id():
    # Pinning test, not a design flaw: a *tight* list item's content (no
    # blank line between items -- the more common list style) becomes a
    # bare "block_text" token with no wrapping element at all (no <p> inside
    # <li>, per CommonMark), so blockref.py deliberately only handles
    # "paragraph" tokens -- see its module docstring. This depends on
    # mistune's internal token-retyping happening before our
    # before_render_hook runs; pinned here so a future mistune version bump
    # that changes that ordering doesn't silently start or stop stripping
    # `^id` markers from list items with nothing catching the change.
    html = render("- item one ^listid\n- item two\n")
    assert " id=" not in html
    assert "^listid" in html  # marker is left untouched, not silently swallowed


def test_block_id_marker_inside_footnote_is_not_assigned_an_id():
    # Pinning test, not a design flaw -- same status as
    # test_tight_list_item_block_reference_marker_is_not_assigned_an_id
    # above, documented in blockref.py's own module docstring: mistune's
    # footnotes plugin renders footnote-item content via its own
    # after_render_hook, on a brand-new BlockState fed straight to
    # md.render_state() -- which runs strictly after every
    # before_render_hook (where blockref's hook is registered) has already
    # finished, on tokens that never included the footnote content to
    # begin with. There's no supported extension point to fix this without
    # reimplementing part of mistune's own footnotes plugin; pinned here so
    # a future mistune version bump that changes this doesn't silently
    # start or stop stripping ^id markers from footnotes with nothing
    # catching the change.
    html = render("See[^1].\n\n[^1]: Footnote text. ^footblk\n")
    assert "^footblk" in html  # marker is left untouched, not silently swallowed
    assert 'id="footblk"' not in html


def test_heading_inside_footnote_is_not_assigned_an_id():
    # Same root cause/status as test_block_id_marker_inside_footnote_is_
    # not_assigned_an_id above, for add_toc_hook's heading-id assignment
    # rather than blockref's block-id assignment. The heading still renders
    # (mistune's own footnotes plugin handles that part fine) -- it just
    # never gets an `id` attribute, unlike every other heading in this
    # codebase (see render.py's _make_heading_id_fn), so it's unreachable
    # from a [[Page#Nested heading]] wikilink and absent from _toc_html's
    # "On this page" nav.
    html = render("See[^1].\n\n[^1]: Line one.\n\n    ## Nested heading\n    more text\n")
    assert "<h2>Nested heading</h2>" in html  # renders, but bare -- no id=


def test_wikilink_to_emoji_only_heading_does_not_match_its_real_id():
    # Pinning test, not a regression guard -- known, deliberately-not-
    # fixed-here limitation (see render.py's _heading_fragment docstring,
    # found auditing this in round 19). A heading with no \\w characters
    # at all (pure emoji/punctuation) slugifies to "", so heading-id
    # assignment falls back to a POSITIONAL id ("section-N", the
    # heading's index among sibling tokens at render time) -- but
    # _heading_fragment() has no way to reconstruct that position from a
    # wikilink's typed heading TEXT alone, so the two disagree: the
    # heading really gets id="section-1", but a [[Page#🎉🎉🎉]] link to
    # it produces the empty fragment "#" instead of "#section-1". Pinned
    # here so a future change to either side doesn't silently swap which
    # failure mode occurs without anyone noticing.
    known = ["Page.md"]
    heading_html = render("## \U0001f389\U0001f389\U0001f389\n\nbody\n", known_paths=known)
    assert 'id="section-1"' in heading_html

    link_html = render("[[Page#\U0001f389\U0001f389\U0001f389]]", known_paths=known)
    href = re.search(r'href="([^"]*)"', link_html).group(1)
    assert href == "/wiki/Page#"  # NOT "/wiki/Page#section-1" -- the known gap


def test_heading_inside_blockquote_is_assigned_an_id():
    # Regression test for a confirmed round-12 audit finding: mistune's own
    # add_toc_hook (mistune/toc.py) only ever iterates state.tokens (the
    # *top-level* token list), never a token's `children` -- where a
    # blockquote's/callout's/list-item's nested content actually lives.
    # A `## Heading` inside a plain `>` blockquote got no `id` attribute at
    # all, silently breaking both [[Page#Heading]] anchoring and the "On
    # this page" TOC, contradicting test_heading_inside_footnote_is_not_
    # assigned_an_id's own comment (that gap is real, but isn't unique to
    # footnotes the way that comment claimed). render.py now walks
    # state.tokens recursively via its own before_render_hook instead of
    # calling add_toc_hook directly.
    html = render("> ## Nested Heading\n> more text\n")
    assert '<h2 id="nested-heading">Nested Heading</h2>' in html


def test_heading_inside_callout_is_assigned_an_id():
    # Same root cause as the blockquote case above -- callout.py's parsed
    # tokens use the identical `children` shape a plain blockquote does.
    html = render("> [!note] Title\n> ## Nested Heading\n> more\n")
    assert '<h2 id="nested-heading">Nested Heading</h2>' in html


def test_heading_inside_loose_list_item_is_assigned_an_id():
    # Same root cause again -- a *loose* list item's content (blank line
    # between items) keeps its nested block tokens (including a heading)
    # under `children`, same as blockquote/callout.
    html = render("- item\n\n  ## List Heading\n  more\n")
    assert '<h2 id="list-heading">List Heading</h2>' in html


def test_nested_heading_id_dedupes_against_top_level_heading():
    # Regression guard: the recursive walk must still share the same
    # used_ids set (and the same "headings claim the id before blockref"
    # ordering) as top-level headings -- a nested heading with the same
    # text as a top-level one must get a distinct, suffixed id, not an
    # exact duplicate.
    html = render("## Same\n\n> ## Same\n> more\n")
    assert html.count('id="same"') == 1
    assert 'id="same_1"' in html


def test_block_reference_marker_adjacent_to_code_span_is_not_stripped():
    # Exercises the "(?:^|\s)" prefix guard specifically (as opposed to
    # test_block_reference_only_matches_trailing_caret_not_mid_sentence,
    # which is actually rejected by the trailing-$ anchor, not this guard):
    # a caret glued directly to a closing code-span backtick must not be
    # mistaken for a block-id marker.
    html = render("See this: `^foo`\n")
    assert " id=" not in html
    assert "^foo" in html


# -- math (Tier 3) --------------------------------------------------------------


def test_inline_math_renders_katex_compatible_span():
    html = render(r"Einstein: $E=mc^2$.")
    assert '<span class="math">\\(E=mc^2\\)</span>' in html


def test_block_math_renders_katex_compatible_div():
    html = render("$$\nf(x) = x^2\n$$\n")
    assert '<div class="math">' in html
    assert "f(x) = x^2" in html


def test_math_inside_list_item_and_blockquote():
    html = render("- item with math $x+1$\n\n> quote with math $y+1$\n")
    assert html.count('class="math"') == 2


def test_math_inside_callout():
    # callout.py's parse_callout parses a callout body's children using
    # `block.block_quote_rules` -- the same list math_in_quote extends with
    # "block_math" (see render.py's math_in_quote/math_in_list
    # registration) -- so math inside a callout works via that shared rule
    # list, not anything callout-specific. Regression test for that
    # cross-feature (callouts + math, added in separate passes) interaction.
    html = render("> [!note]\n> Inline $x+1$ and:\n>\n> $$\n> y = 2x\n> $$\n")
    assert html.count('class="math"') == 2


def test_math_containing_literal_close_paren_escape_is_a_known_limitation():
    # Pinning test, not a design flaw -- documented in render.py's
    # _GFM_PLUGINS comment (round-7 audit): a literal "\)" inside inline
    # math source prematurely closes the \(...\) wrapper KaTeX's
    # *client-side* auto-render script scans for by literal substring
    # match, corrupting the formula in the browser. This isn't fixable on
    # the Python-rendering side (the HTML is already correctly escaped
    # here) -- pinned so a future change to the wrapper delimiters or the
    # math plugin doesn't silently change this without anyone noticing.
    html = render(r"Inline: $\text{foo} \) bar$ done.")
    assert html.count("\\)") == 2  # the spurious mid-content one + the wrapper's real one


def test_math_content_is_escaped():
    html = render(r"$a < b$")
    assert "<b>" not in html  # would indicate unescaped '<' being parsed as a tag
    assert "a &lt; b" in html


# -- regression tests for round-27 audit findings -------------------------


def test_build_target_index_is_called_exactly_once_per_render(monkeypatch):
    # Regression test for a confirmed minor round-27 audit finding:
    # _make_wikilink_renderer() and _make_embed_renderer() each
    # independently called markup.build_target_index(known_paths) --
    # build_markdown() registers BOTH plugins on every single
    # render_page_html() call, so each render triggered TWO separate
    # O(known_paths) index builds over the identical known_paths list,
    # instead of the one build_target_index()'s own docstring says this
    # class of call site should amortize down to. build_markdown() now
    # builds the index ONCE and shares it with both factories.
    import moziwiki.render as render_module

    calls = []
    real_build_target_index = render_module.build_target_index

    def counting_build_target_index(known_paths):
        calls.append(known_paths)
        return real_build_target_index(known_paths)

    monkeypatch.setattr(render_module, "build_target_index", counting_build_target_index)

    render_page_html_body = "See [[Target]] and embed ![[photo.png]] too.\n"
    render_module.render_page_html(render_page_html_body, ["Target.md"])

    assert len(calls) == 1


# -- mermaid fenced blocks (render.WikiHTMLRenderer.block_code) ----------------


def test_mermaid_fence_renders_the_container_mermaid_js_expects():
    # `<pre class="mermaid">` holding the escaped diagram source is mermaid's
    # own documented input shape, and it is also what the no-JS/failed-load
    # state degrades to: a plain code block showing the diagram's source
    # rather than a blank gap.
    html = render_page_html("```mermaid\nflowchart TD\n  A --> B\n```\n", [])
    assert '<pre class="mermaid">' in html
    assert "flowchart TD" in html
    # Not the default fenced-code shape.
    assert 'class="language-mermaid"' not in html


def test_non_mermaid_fence_keeps_the_default_code_block_rendering():
    html = render_page_html("```python\nprint('hi')\n```\n", [])
    assert '<pre><code class="language-python">' in html
    assert 'class="mermaid"' not in html


def test_mermaid_fence_info_string_matching_is_case_insensitive_and_first_word_only():
    # Mirrors how the base implementation derives its own `language-` class:
    # first whitespace-separated word of the info string. A page written with
    # ```Mermaid, or with a trailing attribute, is still a diagram.
    for info in ("mermaid", "Mermaid", "MERMAID", "mermaid title=x"):
        html = render_page_html(f"```{info}\nflowchart TD\n  A --> B\n```\n", [])
        assert '<pre class="mermaid">' in html, info


def test_mermaid_diagram_source_is_html_escaped():
    # A label containing < or & would otherwise break out of the element.
    # Escaping costs nothing at render time because mermaid reads
    # textContent, which decodes the entities back.
    html = render_page_html('```mermaid\nflowchart TD\n  A["<b> & </b>"] --> B\n```\n', [])
    assert "&lt;b&gt;" in html
    assert "&amp;" in html
    assert "<b>" not in html


def test_mermaid_marker_constant_matches_what_the_renderer_emits():
    # routers/views.py gates the 3.5 MB bundle on this exact substring. The
    # constant and the emitted tag drifting apart would silently either stop
    # loading mermaid on diagram pages or load it on every page.
    from moziwiki.render import MERMAID_BLOCK_MARKER

    html = render_page_html("```mermaid\nflowchart TD\n  A --> B\n```\n", [])
    assert MERMAID_BLOCK_MARKER in html


# -- same-note links: [[#Heading]] / [[#^block-id]] / ![[#Heading]] -----------


def test_same_note_heading_link_renders_a_bare_fragment():
    # Obsidian's same-note form. There is no page to resolve, so the href is
    # just the in-page anchor -- no /wiki/ prefix, and it can never take the
    # "not created yet" style.
    html = render_page_html("[[#Some Section]] 참고", [])
    assert '<a class="wikilink" href="#some-section">' in html
    assert "/wiki/" not in html
    assert "wikilink-new" not in html


def test_same_note_heading_link_slug_matches_the_real_heading_id():
    # The whole point of the feature: the fragment has to equal the id the
    # heading hook assigns, or the link scrolls nowhere.
    html = render_page_html("## Some Section\n\n[[#Some Section]]\n", [])
    heading_id = re.search(r'<h2 id="([^"]+)">', html).group(1)
    assert f'href="#{heading_id}"' in html


def test_same_note_link_accepts_a_display_alias():
    html = render_page_html("[[#Some Section|여기]]", [])
    assert ">여기</a>" in html


def test_same_note_block_reference_link_uses_the_block_id_verbatim():
    # `^block-id` is not slugified -- blockref.py assigns that exact string as
    # the paragraph's id, so the fragment must match it byte for byte.
    html = render_page_html("[[#^abc-123]]", [])
    assert 'href="#abc-123"' in html


def test_same_note_block_link_matches_a_real_block_id():
    html = render_page_html("A paragraph. ^abc-123\n\n[[#^abc-123]]\n", [])
    assert 'id="abc-123"' in html
    assert 'href="#abc-123"' in html


def test_same_note_embed_transcludes_the_section():
    # `![[#Heading]]` on its own line pulls that section of THIS document in,
    # the way Obsidian does. (The inline form -- an embed inside a sentence --
    # still renders as a labeled link; see the test below.)
    html = render_page_html("## Some Section\n\nSection body.\n\n![[#Some Section]]\n", [])
    assert html.count("Section body.") == 2
    assert 'class="wiki-embed"' in html


def test_inline_embed_stays_a_link_rather_than_transcluding():
    # Transclusion is block content (headings, paragraphs, lists) and the
    # inline renderer can only emit inline-safe markup, so an embed sitting
    # inside a sentence keeps the labeled-link shape.
    html = render_page_html("text ![[#Some Section]] more", [])
    assert 'class="wiki-embed-note"' in html
    assert 'href="#some-section"' in html


def test_empty_wikilink_and_embed_stay_literal_after_the_target_group_opened_up():
    # `wl_target`/`em_target` became `*` to let the same-note forms match at
    # all; the round-30 guarantee that a target-less, heading-less link is
    # NOT a link has to survive that change.
    for src in ("[[]]", "[[|display only]]", "[[   ]]", "![[]]", "![[   ]]"):
        html = render_page_html(src, [])
        assert "<a" not in html, src
        assert "wiki-embed-note" not in html, src


def test_same_note_links_are_not_page_links_for_the_graph():
    # markup._WIKILINK_RE deliberately keeps `+` on its target group: a
    # same-note anchor is not a relationship between two pages, so it must
    # not become a graph edge or a backlink. If it did, every page citing its
    # own sections would link to itself.
    from moziwiki.markup import extract_wikilinks

    links = extract_wikilinks("[[#Sec]] ![[#Sec]] [[#^blk]] [[RealPage]]")
    assert [link.target for link in links] == ["RealPage"]


# -- note transclusion (`![[Note]]` block embeds) ------------------------------


def _embed_pages():
    from moziwiki.render import embed_context

    pages = {
        "Target.md": (
            "---\ntitle: T\n---\n\n# Target\n\nIntro text.\n\n"
            "## Sec A\n\nSection A body.\n\n## Sec B\n\nB body. ^blk-1\n"
        ),
        "Outer.md": "# Outer\n\n![[Target#Sec A]]\n",
        "Loop.md": "# Loop\n\n![[Loop]]\n",
        "PingPong.md": "# Ping\n\n![[PongPage]]\n",
        "PongPage.md": "# Pong\n\n![[PingPong]]\n",
    }
    return pages, embed_context(pages.get)


def test_block_embed_transcludes_the_whole_note():
    pages, ctx = _embed_pages()
    html = render_page_html("![[Target]]", list(pages), embed=ctx)
    assert 'class="wiki-embed"' in html
    assert "Intro text." in html
    assert "Section A body." in html
    # Frontmatter is split off, not transcluded as content.
    assert "title: T" not in html


def test_block_embed_transcludes_only_the_named_section():
    pages, ctx = _embed_pages()
    html = render_page_html("![[Target#Sec A]]", list(pages), embed=ctx)
    assert "Section A body." in html
    assert "Intro text." not in html
    assert "B body." not in html


def test_block_embed_transcludes_only_the_named_block():
    pages, ctx = _embed_pages()
    html = render_page_html("![[Target#^blk-1]]", list(pages), embed=ctx)
    assert "B body." in html
    assert "Section A body." not in html


def test_block_embed_of_a_missing_section_says_so_in_place():
    # A silently empty gap is indistinguishable from content that isn't there.
    pages, ctx = _embed_pages()
    html = render_page_html("![[Target#Nope]]", list(pages), embed=ctx)
    assert "No such section" in html
    assert "wiki-embed-missing" in html


def test_block_embed_of_an_unresolved_page_keeps_the_create_link():
    pages, ctx = _embed_pages()
    html = render_page_html("![[Nothing Here]]", list(pages), embed=ctx)
    assert "wikilink-new" in html
    assert "Page not created yet" in html


def test_direct_embed_cycle_is_broken_not_recursed():
    pages, ctx = _embed_pages()
    html = render_page_html(pages["Loop.md"], list(pages), embed=ctx)
    assert "Circular embed skipped" in html


def test_indirect_embed_cycle_is_broken_too():
    # A embeds B embeds A -- the stack has to catch this, not just self-embeds.
    pages, ctx = _embed_pages()
    html = render_page_html(pages["PingPong.md"], list(pages), embed=ctx)
    assert "Circular embed skipped" in html


def test_embed_depth_is_capped():
    from moziwiki.render import MAX_EMBED_DEPTH, embed_context

    # A chain longer than the cap, with no repeated page, so only the depth
    # guard can stop it.
    depth = MAX_EMBED_DEPTH + 2
    pages = {f"P{i}.md": f"# P{i}\n\n![[P{i + 1}]]\n" for i in range(depth)}
    pages[f"P{depth}.md"] = f"# P{depth}\n\nbottom.\n"
    html = render_page_html(pages["P0.md"], list(pages), embed=embed_context(pages.get))
    assert "nested deeper than" in html
    assert "bottom." not in html


def test_a_block_embed_consumes_its_own_line():
    """`EMBED_BLOCK_PATTERN` ends at `$`, which under `re.M` stops just
    BEFORE the newline, and `_parse_embed_block` used to hand that one
    character back to mistune's block loop -- which turned it into
    `add_paragraph("\\n")`, an OPEN paragraph the embed's block has no
    business opening. Round 51.

    Two things went wrong at once, and both are asserted here: a following
    setext underline converted the empty paragraph into a heading nobody
    wrote (which also claimed a slug in the TOC and in `[[Page#Heading]]`
    resolution), and a CommonMark type-7 raw HTML block -- the one kind
    that may NOT interrupt a paragraph -- was refused, so `<span>` stayed
    inline and `markup._mask_chunk()`, which correctly reads it as a block
    head, blanked the live wikilink and tag under it out of every index.
    """
    pages = {"Note.md": "# Note\n\nbody.\n"}
    ctx = embed_context_for(pages)

    # No phantom heading, and `---` is the thematic break it is. (The
    # transcluded note brings its own `<h1>`, so the assertions are about
    # the EMPTY heading the stray newline used to manufacture: `<h2></h2>`
    # with an `id` of its own, and an `<h1></h1>` for `===`.)
    html = render_page_html("![[Note]]\n---\nafter\n", list(pages), embed=ctx)
    assert "<h2" not in html
    assert "<hr />" in html
    html = render_page_html("![[Note]]\n===\nafter\n", list(pages), embed=ctx)
    assert "></h1>" not in html
    assert "<p>===" in html

    # The next line starts a block: a type-7 opener opens one.
    html = render_page_html("![[Note]]\n<span>\nSee [[Alpha]] and #realtag\n", ["Note.md", "Alpha.md"])
    assert "&lt;span&gt;" in html
    assert 'class="wikilink"' not in html
    assert 'class="wikitag"' not in html

    # An ordinary paragraph after an embed is untouched.
    html = render_page_html("![[Note]]\ntext [[Alpha]]\n", ["Note.md", "Alpha.md"])
    assert '<a class="wikilink" href="/wiki/Alpha">Alpha</a>' in html


def embed_context_for(pages: dict[str, str]):
    from moziwiki.render import embed_context

    return embed_context(pages.get)


def test_a_section_embed_stops_at_its_own_heading_when_the_source_has_a_stray_fence():
    """`_extract_section()` reads its headings out of
    `markup.mask_fenced_blocks()`, so an unclosed fence inside a LIST ITEM
    -- masked to end of document before round 51 -- hid every heading after
    it and ran the transclusion past its own boundary, splicing a later
    section into the host page.
    """
    from moziwiki.render import _extract_section  # noqa: PLC0415

    source = "# Top\n\n## Sec A\n\n- item\n  ```\n\n## Sec B\n\nconfidential draft [[Beta]]\n"
    section = _extract_section(source, "Sec A")
    assert "Sec B" not in section
    assert "confidential draft" not in section

    pages = {"Src.md": source}
    html = render_page_html("![[Src#Sec A]]\n", ["Src.md", "Beta.md"], embed=embed_context_for(pages))
    assert "Sec B" not in html
    assert "confidential draft" not in html


def test_the_embed_depth_cap_is_three_and_a_literal_six_deep_chain_stops_at_it():
    """`test_embed_depth_is_capped` above builds its chain as
    `MAX_EMBED_DEPTH + 2`, so the fixture grows with the constant and the
    test passes at any value -- round 51 measured `MAX_EMBED_DEPTH` x10
    (3 -> 30) leaving the whole suite green.

    Every page here is written out, so the numbers are the test's and not
    the constant's. Transclusion cost is exponential in depth for a diamond
    (each page embedding two DISTINCT children, so the cycle stack cannot
    stop it). Re-measured on a two-pages-per-level DAG of `cap + 2` levels,
    every page tiny: cap 3 -> 10 pages, 2,300 chars, 0.007 s; cap 8 -> 20
    pages, 77,136 chars, 0.068 s; cap 12 -> 28 pages, 1,276,464 chars,
    1.562 s. `views.py`'s `_MAX_VIEW_EMBED_EXPANSIONS` is the backstop on
    the page-view path and is pinned by a test of its own; a caller of
    `render_page_html()` that does not carry that counter has only this.
    """
    from moziwiki.render import MAX_EMBED_DEPTH, embed_context

    assert MAX_EMBED_DEPTH == 3
    pages = {
        "D0.md": "# D0\n\n![[D1]]\n",
        "D1.md": "# D1\n\n![[D2]]\n",
        "D2.md": "# D2\n\n![[D3]]\n",
        "D3.md": "# D3\n\n![[D4]]\n",
        "D4.md": "# D4\n\n![[D5]]\n",
        "D5.md": "# D5\n\nbottom.\n",
    }
    html = render_page_html(pages["D0.md"], list(pages), embed=embed_context(pages.get))
    assert "nested deeper than" in html
    assert "bottom." not in html
    # Three levels of embed reach the page, the fourth does not -- the
    # absolute shape of the cap, not `MAX_EMBED_DEPTH` counted back out.
    assert ">D3</h1>" in html
    assert ">D4</h1>" not in html


def test_embedded_heading_ids_do_not_collide_with_the_host_document():
    # Host and embedded content share one id space; duplicate ids in a
    # document are invalid HTML and make #fragment links ambiguous.
    pages, ctx = _embed_pages()
    html = render_page_html("## Sec A\n\nhost body.\n\n![[Target#Sec A]]\n", list(pages), embed=ctx)
    ids = re.findall(r'<h[1-6] id="([^"]+)"', html)
    assert len(ids) == len(set(ids)), ids


def test_embed_without_a_source_falls_back_to_the_link_shape():
    # Every caller that renders a page in isolation (no storage in scope)
    # keeps the pre-transclusion behaviour.
    html = render_page_html("![[Target]]", ["Target.md"])
    assert "wiki-embed-note" in html
    assert "/wiki/Target" in html


def test_image_embed_on_its_own_line_is_still_an_image():
    pages, ctx = _embed_pages()
    html = render_page_html("![[diagram.png]]", list(pages), embed=ctx)
    assert 'class="wiki-embed-image"' in html
    assert "/assets/diagram.png" in html


def test_a_transcluded_note_resolves_its_own_alias_links():
    """The recursive render carried the prebuilt indexes down but not the alias
    index, so a link written in alias form resolved on the note's own page and
    rendered as a red link the moment that note was embedded somewhere else.

    The reader sees two different answers for the same link depending on which
    page they are looking at."""
    from moziwiki.markup import build_alias_index  # noqa: PLC0415
    from moziwiki.render import embed_context  # noqa: PLC0415

    pages = {
        "System-Overview.md": '---\naliases: ["System Overview"]\n---\n\nbody\n',
        "Note.md": "see [[System Overview]]\n",
    }
    alias_index = lambda: build_alias_index(list(pages.items()))  # noqa: E731

    direct = render_page_html(pages["Note.md"], list(pages), alias_index=alias_index)
    assert "wikilink-new" not in direct, "sanity: it resolves on its own page"

    embedded = render_page_html("![[Note]]\n", list(pages), embed=embed_context(pages.get), alias_index=alias_index)
    assert 'class="wiki-embed"' in embedded, "sanity: it really did transclude"
    assert "wikilink-new" not in embedded, "the same link must resolve inside the embed too"


# -- round 47 ---------------------------------------------------------------


def test_slug_wikilink_pattern_does_not_backtrack_on_a_heading():
    """`_SLUG_WIKILINK_RE` is a FOURTH wikilink regex, added after round 13's
    ReDoS fix and never given its `[` exclusion.

    The two round-13 regression tests above put the pathological string in a
    PARAGRAPH, which never reaches `slugify_heading()` -- so they passed
    while the identical input in a HEADING took ~15s. It runs on every
    heading's raw text and on every heading-looking line of a transcluded
    body, and `GET /orphan-assets` renders every page in the vault, so one
    such page made a wiki-wide report pay the cost on every request.
    """
    payload = "[[" * 12000 + "x"

    start = time.process_time()
    render_page_html("# " + payload, [])
    elapsed = time.process_time() - start
    assert elapsed < 3.0, f"took {elapsed:.2f}s -- looks like the heading-path ReDoS regressed"

    # The round-45 shape this must NOT go back to breaking: a heading
    # carrying bracketed prose is real content in this wiki, so the fix is
    # the tempered classes, not round 13's blanket `[` exclusion.
    html = render_page_html("# [[Project#2.1 `[확인됨]` 표기|§2.1]]\n", ["Project.md"])
    assert 'id="21"' in html, html


def test_a_transclusion_does_not_end_at_a_hash_line_inside_a_fenced_block():
    """`_extract_section()` scanned the raw body, so a `# comment` line
    inside a ```` ```python ```` block read as a heading.

    It cut the section short there -- and because the cut landed between the
    opening fence and its closer, the fragment carried an UNCLOSED fence
    into the host document, where it swallows everything after the embed.
    """
    from moziwiki.render import embed_context

    pages = {
        "Note.md": "# Alpha\n\n```python\n# not a heading\nx = 1\n```\n\nafter fence\n\n# Beta\n\nbeta body\n",
    }
    html = render_page_html("![[Note#Alpha]]\n\nhost text after\n", list(pages), embed=embed_context(pages.get))

    assert 'class="wiki-embed"' in html  # sanity: it really did transclude
    assert "after fence" in html, "the section was cut at the in-fence '#' line"
    assert "beta body" not in html, "the section must still stop at the real next heading"
    assert "host text after" in html, "an unclosed fence swallowed the rest of the host page"


def test_a_whole_line_embed_still_transcludes_when_it_carries_a_display_alias():
    """`md.block.register(..., before="paragraph")` named no real rule, so
    `insert_rule` swallowed the ValueError and APPENDED `wikiembed_block`
    after the GFM table rules.

    `nptable` matches any line containing a `|`, which is every whole-line
    embed with a display alias -- it claimed the line, failed to parse it as
    a table, and fell back to a paragraph holding an INLINE embed. So
    `![[Note]]` transcluded and `![[Note|Alias]]` silently degraded to a
    labeled link, an asymmetry docs/SPEC.md §5.3.5 does not have.
    """
    from moziwiki.render import embed_context  # noqa: PLC0415

    pages = {"Target.md": "# Target\n\n## Sec A\n\nSection A body.\n"}
    ctx = embed_context(pages.get)

    for source in ("![[Target|배경]]", "![[Target#Sec A|배경]]"):
        html = render_page_html(source, list(pages), embed=ctx)
        assert 'class="wiki-embed"' in html, f"{source} did not transclude: {html}"
        assert "Section A body." in html, html
        assert "wiki-embed-note" not in html, f"{source} degraded to a labeled link: {html}"

    # The rule now sits ahead of `table`/`nptable`, so check it did not take
    # the tables with it: only a line that is NOTHING but an embed matches.
    assert "<table>" in render_page_html("| a | b |\n|---|---|\n| 1 | 2 |\n", [])


def test_a_block_embed_finds_a_marker_containing_a_combining_mark():
    """`_extract_block` carried its own `[\\w-]*` copy of blockref's block-id
    pattern, without `COMBINING_MARK_CHAR_CLASS_RANGES`.

    `\\w` matches no Mn/Mc/Me codepoint, so the run stopped at the mark, the
    trailing `[ \\t]*$` was never reached and the WHOLE match failed. The two
    halves of `^block-id` then disagreed: blockref.py assigned the id and
    `[[Page#^id]]` navigated to it, while `![[Page#^id]]` reported "No such
    block" for a block that plainly exists.
    """
    from moziwiki.render import embed_context  # noqa: PLC0415

    # NFD -- how macOS types it, base "e" plus a separate combining acute.
    marker = unicodedata.normalize("NFD", "café")
    pages = {"Target.md": f"# Target\n\nSome important note. ^{marker}\n"}

    # blockref.py NFC-normalizes the id it mints; the marker in the source
    # stays NFD, which is exactly the pair `_extract_block` has to reconcile.
    nfc = unicodedata.normalize("NFC", marker)
    assert f'id="{nfc}"' in render_page_html(pages["Target.md"], []), "sanity: blockref assigned the id"

    html = render_page_html(f"![[Target#^{marker}]]", list(pages), embed=embed_context(pages.get))
    assert "No such block" not in html, html
    assert "Some important note." in html, html


def test_a_block_embed_transcludes_the_whole_paragraph_not_just_its_last_line():
    """`_extract_block` sliced a single physical LINE, but the `^block-id` it
    matched names the paragraph blockref.py hung the id on.

    A hard-wrapped paragraph was transcluded with everything before its last
    line silently dropped -- an embedded quote starting mid-thought, with no
    notice that anything was missing, while `[[Note#^blk]]` highlights all of
    it.
    """
    from moziwiki.render import embed_context  # noqa: PLC0415

    pages = {"Target.md": "# Target\n\nFirst line of the paragraph\nsecond line of the same one. ^blk\n"}
    html = render_page_html("![[Target#^blk]]", list(pages), embed=embed_context(pages.get))

    assert 'class="wiki-embed"' in html  # sanity: it really did transclude
    assert "First line of the paragraph" in html, html
    assert "second line of the same one." in html, html
    assert "^blk" not in html, "the marker itself is still stripped"


def test_a_block_embed_does_not_reach_a_marker_inside_a_fenced_block():
    # The block unit is now the whole blank-line-delimited block, so a
    # `^blk` inside a fence would splice the block's UNCLOSED opening fence
    # into the host -- the same failure
    # test_a_transclusion_does_not_end_at_a_hash_line_inside_a_fenced_block
    # closed for sections. blockref.py assigns no id there either.
    from moziwiki.render import embed_context  # noqa: PLC0415

    pages = {"Target.md": "# Target\n\n```python\nx = 1  # ^blk\n```\n"}
    html = render_page_html("![[Target#^blk]]\n\nhost text after\n", list(pages), embed=embed_context(pages.get))

    assert "No such block" in html, html
    assert "host text after" in html, html


def test_a_transclusion_does_not_shear_on_a_line_break_splitlines_sees_and_the_renderer_does_not():
    r"""`mask_fenced_blocks` preserves character OFFSETS, not `splitlines()`'
    line count.

    `splitlines()` also breaks on \x0b \x0c \x1c \x1d \x1e \x85 U+2028 U+2029,
    and blanking a fenced line turns any of those into a space -- deleting a
    break from the masked copy alone, so `scan_lines` ran SHORT of `lines`.
    `_extract_section` indexed `scan_lines` by `lines` indices and raised
    IndexError (an HTTP 500 for every reader of any page transcluding that
    file's last section); `_extract_block` iterated the short list and
    silently emitted the wrong source lines. mistune itself splits on `\n`
    and nothing else, which is the split both now use.
    """
    from moziwiki.render import _extract_block, _extract_section  # noqa: PLC0415

    for codepoint in (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029):
        fence = "```\nx" + chr(codepoint) + "y\n```\n"
        section = "# A\n\n" + fence + "\nkeep\n\n# B\n\nafter B\n"
        assert _extract_section(section, "B") == "# B\n\nafter B", hex(codepoint)

        block = "# A\n\n" + fence + "\nThe referenced paragraph. ^blk\n"
        assert _extract_block(block, "blk") == "The referenced paragraph.", hex(codepoint)


def test_a_block_embed_does_not_swallow_the_block_that_abuts_its_paragraph():
    """`_extract_block` walked back to the nearest BLANK LINE and then
    stepped over only a leading run of ATX headings.

    blockref.py hangs the id on one `<p>`, so anything else in the returned
    fragment carries no `^id` at all -- and at least four blocks routinely
    abut a paragraph with no blank line between them. With a setext title the
    host document also inherited the source page's own `<h1>`, the same shape
    views.py was fixed for in round 47.
    """
    from moziwiki.render import _extract_block, embed_context  # noqa: PLC0415

    abutting = {
        "interrupting ATX heading": "Some intro prose.\n# A Heading\nThe referenced paragraph. ^blk\n",
        "setext heading": "Doc Title\n=========\nThe referenced paragraph. ^blk\n",
        "GFM table": "| a | b |\n|---|---|\n| 1 | 2 |\nThe referenced paragraph. ^blk\n",
        "thematic break": "before text\n\n***\nThe referenced paragraph. ^blk\n",
        "closed fence": "```\ncode\n```\nThe referenced paragraph. ^blk\n",
        # A CommonMark §4.6 type-1..5 raw HTML block is a fifth -- round
        # 49. It opens and closes on its own line, so mistune ends the
        # paragraph before it and starts a fresh one after; the docstring's
        # four-shape list read as the complete set of abutting blocks and
        # was not. The comment case is the one a reader notices: the host
        # page showed the escaped text of a note the source page's author
        # wrote to HIDE something.
        "HTML comment": "para one\n<!-- hidden note -->\nThe referenced paragraph. ^blk\n",
        "declaration": "para one\n<!DOCTYPE html>\nThe referenced paragraph. ^blk\n",
        "pre block": "para one\n<pre>y</pre>\nThe referenced paragraph. ^blk\n",
        "CDATA section": "para one\n<![CDATA[ x ]]>\nThe referenced paragraph. ^blk\n",
        "processing instruction": "para one\n<?php x ?>\nThe referenced paragraph. ^blk\n",
    }
    for name, body in abutting.items():
        assert _extract_block(body, "blk") == "The referenced paragraph.", name
        pages = {"Target.md": body}
        html = render_page_html("![[Target#^blk]]", list(pages), embed=embed_context(pages.get))
        assert "The referenced paragraph." in html, name
        assert "<h1" not in html, name
        assert "<table>" not in html, name
        assert "<hr" not in html, name

    # The widening round 47 added is untouched: a hard-wrapped paragraph is
    # still returned whole, and so is the quote or list item it lives in.
    assert _extract_block("first line\nsecond line of the same one. ^blk\n", "blk") == (
        "first line\nsecond line of the same one."
    )
    assert _extract_block("> quote\nThe referenced paragraph. ^blk\n", "blk") == ("> quote\nThe referenced paragraph.")


def test_an_inline_embed_of_a_missing_page_says_so():
    """Regression test for a confirmed round-50 audit finding.
    `render_embed` resolved the target, branched on it, and then discarded
    the answer: both arms returned the same `wiki-embed-note` span and
    differed only in the href, so `- ![[Real.md]]` and `- ![[Missing.md]]`
    rendered as two visually identical italic "↳ embeds" links.

    Nothing was red, nothing carried `wikilink-new`'s `+` cue, nothing had
    the tooltip, and there was no empty gap to notice either -- while
    `render_wikilink`, the BLOCK embed path and the missing-ATTACHMENT path
    (called one branch up in this same function) all state what happened in
    place. This is the path that runs for an embed in a list item, a table
    cell, a heading, a callout body or mid-sentence.
    """
    html = render_page_html("- ![[Real.md]]\n- ![[Missing.md]]\n", ["Real.md"])
    assert '<a class="wikilink wikilink-new" href="/wiki/Missing" title="Page not created yet">' in html
    # The resolved sibling stays an ordinary link -- the two must not look
    # the same, which is the whole finding.
    assert '<a href="/wiki/Real">Real.md</a>' in html
    assert html.count("wikilink-new") == 1

    # Every inline position, not just the list item.
    for name, source in {
        "table cell": "| a |\n|---|\n| ![[Missing.md]] |\n",
        "blockquote": "> ![[Missing.md]]\n",
        "heading": "# ![[Missing.md]]\n",
        "mid-sentence": "See ![[Missing.md]] here.\n",
        "inside emphasis": "**![[Missing.md]]**\n",
    }.items():
        assert 'class="wikilink wikilink-new"' in render_page_html(source, ["Real.md"]), name

    # A same-note section embed can never be "not created yet".
    assert "wikilink-new" not in render_page_html("See ![[#Heading]] here.\n", [])


# -- round 52 ---------------------------------------------------------------


def test_a_block_embed_refuses_a_marker_that_does_not_end_its_block():
    """`_extract_block` matched a `^block-id` ending any LINE; blockref.py
    mints an id only when the run ends the whole rstripped PARAGRAPH.

    So the two halves disagreed about what a block reference IS, and the
    disagreement was silent in the one direction that matters. A marker at
    the end of a NON-FINAL line of a hard-wrapped paragraph gets no id
    anywhere -- the source page shows it as literal text and `[[Note#^blk]]`
    goes nowhere, both visible mistakes -- while `![[Note#^blk]]` returned
    the block's start up to the marker and presented that truncated sentence
    as the whole quotation, with no notice. Round 47 fixed exactly this
    defect from the other end.
    """
    from moziwiki.render import _extract_block, embed_context  # noqa: PLC0415

    unassigned = {
        # The marker ends line 1 of a two-line paragraph.
        "mid-paragraph": "Alpha beta ^blk\ncontinues here\n",
        # A setext underline follows the marker inside the same block.
        "setext title": "Title ^blk\n=====\n\nbody\n",
        # A heading is not a paragraph, so blockref hangs no id on it; the
        # marker is folded into the heading's own slug instead.
        "atx heading": "# Title ^blk\n\nbody\n",
        "quoted atx heading": "> # Title ^blk\n\nbody\n",
    }
    for name, body in unassigned.items():
        assert 'id="blk"' not in render_page_html(body, []), f"{name}: sanity, blockref assigns no id"
        assert _extract_block(body, "blk") is None, name

        pages = {"Target.md": body}
        html = render_page_html("![[Target#^blk]]", list(pages), embed=embed_context(pages.get))
        assert "No such block" in html, name
        assert "continues here" not in html, name

    # The shapes that DO carry an id are untouched: the marker ending the
    # paragraph, hard-wrapped or not, and the quote it lives in.
    assert _extract_block("Alpha beta\ncontinues here ^blk\n", "blk") == "Alpha beta\ncontinues here"
    assert _extract_block("Alpha beta ^blk\n", "blk") == "Alpha beta"
    assert _extract_block("> quote\nThe referenced paragraph. ^blk\n", "blk") == "> quote\nThe referenced paragraph."


def test_a_section_embed_finds_a_heading_inside_a_callout_or_a_blockquote():
    """`_extract_section` matched `^(#{1,6})\\s+` anchored at column 0, so it
    could not see the nested headings round 12's `_make_heading_id_hook`
    deliberately gives an `id` to.

    `[[Note#Section]]` navigated to such a heading while `![[Note#Section]]`
    answered "No such section" for the same heading on the same page.
    """
    from moziwiki.render import _extract_section, embed_context  # noqa: PLC0415

    nested = {
        "blockquote": "> # Section\n> body text\n",
        "callout": "> [!note] T\n> # Section\n> body text\n",
        "list item": "- item\n\n  # Section\n\n  body text\n",
    }
    for name, body in nested.items():
        assert 'id="section"' in render_page_html(body, []), f"{name}: sanity, the id hook reaches it"
        assert _extract_section(body, "Section") is not None, name

        pages = {"Target.md": body}
        html = render_page_html("![[Target#Section]]", list(pages), embed=embed_context(pages.get))
        assert "No such section" not in html, name
        assert "body text" in html, name

    # A quoted section ends where its quote does -- a blank line closes a
    # blockquote, so the page's ordinary text after it is not swept in.
    assert _extract_section("> # Section\n> body\n\nafter the quote\n", "Section") == "> # Section\n> body"

    # ...and a heading at a DIFFERENT depth is not a boundary in either
    # direction: a quoted heading inside a top-level section is part of it.
    assert _extract_section("# Section\n\nintro\n\n> # Quoted\n> q\n\nmore\n", "Section") == (
        "# Section\n\nintro\n\n> # Quoted\n> q\n\nmore"
    )


def test_a_transcluded_section_owns_its_subsections():
    """`_extract_section`'s `len(m.group(1)) <= level` boundary was untested:
    mutating it to `>=` truncated every transclusion at its first
    sub-heading and the whole suite stayed green.

    No test both embedded a section and put a deeper heading under it, so
    the one structural fact this function exists to get right -- that a
    section owns its subsections -- was asserted nowhere.
    """
    from moziwiki.render import _extract_section, embed_context  # noqa: PLC0415

    body = "# Top\n\nintro\n\n## Section\n\nalpha\n\n### Sub\n\nbeta\n\n## Next\n\ngamma\n"
    assert _extract_section(body, "Section") == "## Section\n\nalpha\n\n### Sub\n\nbeta"

    pages = {"Target.md": body}
    html = render_page_html("![[Target#Section]]", list(pages), embed=embed_context(pages.get))
    for kept in ("alpha", "Sub", "beta"):
        assert kept in html, kept
    for dropped in ("intro", "Next", "gamma"):
        assert dropped not in html, dropped


def test_the_embed_expansion_budget_allows_exactly_as_many_embeds_as_it_names():
    """`_embed_source_body`'s `ctx.expansions[0] <= 0` boundary was untested:
    `<` passes the budget's own last unit through and only raises one embed
    later, so every caller's cap is silently off by one.

    The absolute numbers are the point -- a budget of 1 expands 1 and
    refuses the 2nd, a budget of 2 expands 2 and refuses the 3rd -- not a
    count derived from whatever the callers happen to pass.
    """
    import pytest  # noqa: PLC0415

    from moziwiki.render import EmbedExpansionsExhausted, embed_context  # noqa: PLC0415

    pages = {"Target.md": "the transcluded body\n"}

    assert (
        render_page_html("![[Target.md]]\n", list(pages), embed=embed_context(pages.get, 1)).count(
            "the transcluded body"
        )
        == 1
    )

    with pytest.raises(EmbedExpansionsExhausted):
        render_page_html("![[Target.md]]\n\n![[Target.md]]\n", list(pages), embed=embed_context(pages.get, 1))

    assert (
        render_page_html("![[Target.md]]\n\n![[Target.md]]\n", list(pages), embed=embed_context(pages.get, 2)).count(
            "the transcluded body"
        )
        == 2
    )

    with pytest.raises(EmbedExpansionsExhausted):
        render_page_html(
            "![[Target.md]]\n\n![[Target.md]]\n\n![[Target.md]]\n", list(pages), embed=embed_context(pages.get, 2)
        )

    # 0 refuses the first one outright.
    with pytest.raises(EmbedExpansionsExhausted):
        render_page_html("![[Target.md]]\n", list(pages), embed=embed_context(pages.get, 0))


@pytest.mark.parametrize(
    ("text", "html"),
    [
        ("a\n\n<!-- x -->\n\nb\n", "<p>a</p>\n<p>b</p>\n"),
        ("<!--\nx\n\n<b>y</b>\n-->\nb\n", "<p>b</p>\n"),
        ("a <!-- x --> b <!-- y -->\n", "<p>a  b </p>\n"),
        ("a\n<!-- x -->\n<!-- y -->\n", "<p>a</p>\n"),
        ("a <!-- x -- y --> b\n", "<p>a  b</p>\n"),
        ("## Install <!-- omit in toc -->\n", '<h2 id="install">Install </h2>\n'),
        ("## Setup <!-- was `Install` -->\n", '<h2 id="setup">Setup </h2>\n'),
        ("## The `<!-- x -->` tag\n", '<h2 id="the-x-tag">The <code>&lt;!-- x --&gt;</code> tag</h2>\n'),
        ("<!-- x --> <script>y</script>\n", "<p>&lt;script&gt;y&lt;/script&gt;</p>\n"),
        ("> <!-- x -->\n> q\n", "<blockquote>\n<p>q</p>\n</blockquote>\n"),
        # Shown: code, and a comment nobody closed.
        ("`<!-- x -->`\n", "<p><code>&lt;!-- x --&gt;</code></p>\n"),
        ("```\n<!-- x -->\n```\n", "<pre><code>&lt;!-- x --&gt;\n</code></pre>\n"),
        ("a <!-- x\n", "<p>a &lt;!-- x</p>\n"),
        # A comment that a comment's removal would put together is text, not markup.
        ("<!-<!-- x -->- y -->\n", None),
    ],
)
def test_an_html_comment_is_not_shown(text, html):
    shown = render_page_html(text, [])
    if html is None:
        assert "<!-" not in shown
    else:
        assert shown == html


def test_many_unclosed_comments_take_linear_time():
    started = time.perf_counter()
    render_page_html("<div>\n" + "<!--" * 200_000 + "\n", [])
    render_page_html("a " + "<!-- " * 20_000 + "\n\n# " + "<!-- " * 20_000 + "\n", [])
    assert time.perf_counter() - started < 5
