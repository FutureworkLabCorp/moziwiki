"""Tests for wiki_api.render: the mistune pipeline (Tier 1 GFM, callouts,
wikilinks/embeds/tags/comments, block references, math) — see
docs/POC_SPEC.md §5.3.
"""

import re

from wiki_api.render import render_page_html


def render(md: str, known_paths: list[str] | None = None) -> str:
    return render_page_html(md, known_paths or [])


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


def test_wikilink_pipe_display_breaks_table_cell():
    # Pinning test, not a regression guard: a [[Target|Display]] wikilink's
    # own "|" is misread as a GFM table cell separator, since mistune's
    # table plugin splits cells at the block level before wikilinks are
    # inline-parsed. Known, documented limitation (see render.py's module
    # docstring) -- this test exists so a future change to either plugin
    # doesn't silently swap which failure mode occurs without anyone
    # noticing. A table with no pipe-display wikilinks (test_table, and
    # test_wikilink_resolves_to_known_page's own [[hello]] without a
    # display) is unaffected.
    html = render("| Col |\n|---|\n| [[Page|Display]] |\n", known_paths=["Page.md"])
    assert "<table>" not in html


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
    assert "same_1" in html  # mistune's add_toc_hook dedup suffix


# -- callouts (Tier 2.5) ------------------------------------------------------


def test_basic_callout():
    html = render("> [!note] A title\n> body text\n")
    assert 'class="callout callout-note"' in html
    assert '<div class="callout-title">A title</div>' in html
    assert "body text" in html


def test_callout_default_title_from_type_when_no_title_given():
    html = render("> [!warning]\n> content\n")
    assert "Warning" in html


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
    assert 'href="/wiki/notes/hello.md"' in html
    assert 'class="wikilink"' in html


def test_wikilink_display_text():
    html = render("[[hello|Say Hi]]", known_paths=["hello.md"])
    assert ">Say Hi<" in html


def test_wikilink_unresolved_gets_new_class():
    html = render("[[nope]]", known_paths=[])
    assert "wikilink-new" in html


def test_wikilink_heading_anchor_matches_real_heading_slug():
    known = ["target.md"]
    link_html = render("[[target#My Section]]", known_paths=known)
    heading_html = render("## My Section", known_paths=known)
    assert "#my-section" in link_html
    assert 'id="my-section"' in heading_html


def test_image_embed_renders_img_tag():
    html = render("![[photo.png]]")
    assert '<img class="wiki-embed-image" src="/assets/photo.png"' in html


def test_note_embed_renders_inline_link_not_block_div():
    html = render("Text ![[other]] more text", known_paths=["other.md"])
    assert "<span" in html
    assert "<div" not in html  # must not nest a block element inside <p>


def test_tag_renders_as_link():
    html = render("#project")
    assert 'href="/tags/project"' in html


def test_comment_is_removed():
    html = render("before %%hidden%% after")
    assert "hidden" not in html
    assert "before" in html
    assert "after" in html


def test_wikilink_and_tag_not_mangled_inside_fenced_code():
    html = render("```\n[[not a link]]\n#not a tag\n```\n")
    assert "[[not a link]]" in html
    assert "wikilink" not in html
    assert "wikitag" not in html


# -- block references (Tier 3) ------------------------------------------------


def test_block_reference_id_is_stripped_and_assigned():
    html = render("This is an important paragraph. ^myblock\n")
    assert 'id="myblock"' in html
    assert "^myblock" not in html
    assert "This is an important paragraph." in html


def test_block_reference_wikilink_resolves_to_verbatim_anchor():
    html = render("See [[target#^myblock]].", known_paths=["target.md"])
    assert 'href="/wiki/target.md#myblock"' in html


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
    # order, not document order; render.py registers add_toc_hook before
    # blockref specifically so a [[Page#Heading]] wikilink reliably lands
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
    assert '<div class="callout callout-note">' in html


def test_math_content_is_escaped():
    html = render(r"$a < b$")
    assert "<b>" not in html  # would indicate unescaped '<' being parsed as a tag
    assert "a &lt; b" in html
