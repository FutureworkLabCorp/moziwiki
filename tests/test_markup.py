"""Tests for wiki_api.markup: frontmatter, wikilink/tag extraction, path resolution."""

from wiki_api.markup import extract_tags, extract_wikilinks, resolve_target_path, split_frontmatter, unique_id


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


def test_extract_tags():
    assert extract_tags("#project and #project/sub, but not a C# language") == {"project", "project/sub"}


def test_extract_tags_ignores_atx_heading_hash_at_line_start():
    # "#" immediately followed by a space (as in ATX headings) never forms
    # a valid tag under the tag regex's [A-Za-z] first-char requirement.
    assert extract_tags("# Heading\nSome #realtag here") == {"realtag"}


def test_resolve_target_path_exact_and_bare_name():
    known = ["notes/hello.md", "world.md"]
    assert resolve_target_path("hello", known) == "notes/hello.md"
    assert resolve_target_path("world", known) == "world.md"
    assert resolve_target_path("world.md", known) == "world.md"


def test_resolve_target_path_missing_returns_none():
    assert resolve_target_path("nope", ["world.md"]) is None


def test_resolve_target_path_ambiguous_picks_deterministic_match():
    known = ["b/dup.md", "a/dup.md"]
    assert resolve_target_path("dup", known) == "a/dup.md"  # min() -> sorts first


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
