"""Tests for wiki_api.render: the mistune pipeline (Tier 1 GFM, callouts,
wikilinks/embeds/tags/comments) — see docs/POC_SPEC.md §5.3.
"""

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
