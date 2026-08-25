"""Direct storage-layer tests for get_link_graph — the wiki-wide node/edge
graph behind the graph view, computed on the fly like backlinks/recent-changes
(see test_backlinks_and_recent_changes.py for that pattern)."""

import unicodedata
from pathlib import Path

import pytest

from wiki_api.storage.base import GraphEdge
from wiki_api.storage.local import LocalFileStorage


@pytest.fixture
def storage(tmp_path: Path) -> LocalFileStorage:
    return LocalFileStorage(root=tmp_path / "wiki")


def test_link_graph_nodes_are_every_page(storage: LocalFileStorage) -> None:
    storage.write_page("a.md", "no links", author="alice")
    storage.write_page("dir/b.md", "also no links", author="alice")

    graph = storage.get_link_graph()
    assert graph.nodes == ["a.md", "dir/b.md"]
    assert graph.unresolved == []
    assert graph.edges == []


def test_link_graph_edge_between_resolved_pages(storage: LocalFileStorage) -> None:
    storage.write_page("hello.md", "hi", author="alice")
    storage.write_page("world.md", "See [[hello]].", author="alice")

    graph = storage.get_link_graph()
    assert GraphEdge(source="world.md", target="hello.md") in graph.edges
    assert graph.unresolved == []


def test_link_graph_unresolved_target_becomes_its_own_node(storage: LocalFileStorage) -> None:
    storage.write_page("world.md", "See [[missing]].", author="alice")

    graph = storage.get_link_graph()
    # ".md"-normalized, not the raw "missing" -- see
    # markup.normalize_wikilink_target's docstring: this is what makes
    # "[[missing]]" and "[[missing.md]]" collapse into the same unresolved
    # node instead of two separate ones (round-7 audit fix).
    assert graph.unresolved == ["missing.md"]
    assert GraphEdge(source="world.md", target="missing.md") in graph.edges


def test_link_graph_unresolved_targets_that_differ_only_by_md_suffix_collapse_to_one_node(
    storage: LocalFileStorage,
) -> None:
    storage.write_page("world.md", "See [[Missing]] and [[Missing.md]].", author="alice")

    graph = storage.get_link_graph()
    assert graph.unresolved == ["Missing.md"]  # one node, not two


def test_link_graph_excludes_self_links(storage: LocalFileStorage) -> None:
    storage.write_page("self.md", "Links to [[self]].", author="alice")

    graph = storage.get_link_graph()
    assert graph.edges == []
    assert graph.unresolved == []


def test_link_graph_dedupes_repeated_links_to_same_target(storage: LocalFileStorage) -> None:
    storage.write_page("hello.md", "hi", author="alice")
    storage.write_page("world.md", "See [[hello]] and again [[hello]].", author="alice")

    graph = storage.get_link_graph()
    assert graph.edges.count(GraphEdge(source="world.md", target="hello.md")) == 1


def test_link_graph_skips_non_utf8_md_file_without_crashing(storage: LocalFileStorage, tmp_path: Path) -> None:
    storage.write_page("world.md", "hello", author="alice")
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8 [[world]]")

    graph = storage.get_link_graph()  # doesn't raise UnicodeDecodeError
    assert graph.nodes == ["bad.md", "world.md"]


def test_link_graph_page_tags_merges_inline_and_frontmatter(storage: LocalFileStorage) -> None:
    storage.write_page("a.md", "---\ntags: [alpha]\n---\n#beta body", author="alice")
    storage.write_page("b.md", "no tags here", author="alice")

    graph = storage.get_link_graph()
    assert graph.page_tags == {"a.md": ["alpha", "beta"]}  # b.md omitted, not mapped to []


# -- regression tests for round-20 audit findings -------------------------


def test_link_graph_does_not_list_a_concurrently_deleted_page_as_a_node_or_resolved_edge(
    storage: LocalFileStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed minor round-20 audit finding:
    get_link_graph() built `nodes`/its link-resolution index from an
    unlocked list_page_paths() snapshot, then read each page's content
    under its own per-page lock -- a page deleted by a concurrent
    delete_page() after the snapshot but before the scan reached it (a)
    stayed in `nodes` (never revalidated) and (b) still resolved as a
    normal, live edge target for any OTHER page's [[wikilink]] to it,
    instead of landing in `unresolved` the way the graph view's dashed/
    hollow node styling exists specifically to distinguish."""
    storage.write_page("Target.md", "the target page", author="alice")
    storage.write_page("Linker.md", "[[Target]]", author="alice")

    real_list_page_paths = LocalFileStorage.list_page_paths

    def list_page_paths_then_race_a_delete(self):
        paths = real_list_page_paths(self)
        self.delete_page("Target.md", author="bob")
        return paths

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", list_page_paths_then_race_a_delete)

    graph = storage.get_link_graph()

    assert "Target.md" not in graph.nodes
    # The edge to "Target.md" still exists (edges point to a target
    # string whether resolved or not) -- what must change is which BUCKET
    # that target string falls into: no longer a real node (a normal,
    # resolved-looking edge, indistinguishable from a live page in the
    # graph view), but `unresolved` (the dashed/hollow style that view
    # deliberately uses for "no real page here").
    assert GraphEdge(source="Linker.md", target="Target.md") in graph.edges
    assert "Target.md" in graph.unresolved
    assert not storage.page_exists("Target.md")


def test_link_graph_still_lists_a_page_that_exists_but_has_unreadable_content(
    storage: LocalFileStorage,
    tmp_path: Path,
) -> None:
    """Regression guard for the fix above: a page that's genuinely still
    there (a real, live node -- just not UTF-8-decodable, so it can't be
    scanned as a link/tag SOURCE) must NOT be treated the same as a
    deleted one -- this is test_link_graph_skips_non_utf8_md_file_without_
    crashing's own scenario, kept passing by a first draft of the fix
    above that initially conflated "unreadable" with "deleted"."""
    storage.write_page("world.md", "See [[bad]].", author="alice")
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8")

    graph = storage.get_link_graph()

    assert graph.nodes == ["bad.md", "world.md"]
    # bad.md is still a real node/link target, so the link to it resolves
    # normally instead of falling into `unresolved`.
    assert GraphEdge(source="world.md", target="bad.md") in graph.edges
    assert graph.unresolved == []


def test_link_graph_unresolved_target_nfc_normalizes_different_compositions_to_one_entry(
    storage: LocalFileStorage,
) -> None:
    """Regression test for a confirmed minor round-20 audit finding:
    get_link_graph()'s unresolved-wikilink branch built its node identity
    from `markup.normalize_wikilink_target(link.target)` -- which only
    ever appends/case-fixes the trailing ".md", never touching Unicode
    composition -- without the NFC-normalization `resolve_target_path()`/
    `_lock_for()`/`get_backlinks()` were all separately hardened with in
    earlier rounds. Two links to the same not-yet-created page, typed in
    different (but visually identical) Unicode compositions, used to
    produce two separate "unresolved" node identities for what a user
    sees as one missing page."""
    nfc = unicodedata.normalize("NFC", "café")
    nfd = unicodedata.normalize("NFD", "café")
    assert nfc != nfd  # sanity: genuinely different code points

    storage.write_page("page1.md", f"[[{nfc}]]", author="alice")
    storage.write_page("page2.md", f"[[{nfd}]]", author="bob")

    graph = storage.get_link_graph()

    assert graph.unresolved == ["café.md"]


def test_a_link_inside_a_list_item_code_block_is_not_a_graph_node(storage: LocalFileStorage) -> None:
    """The layer the phantom-link bug was described AT, rather than the layer
    it was fixed at.

    `markup` tests pin that the extractor stops seeing the link; the harm was
    always further out -- a page documenting this wiki's own syntax put a red
    "missing page" node on the wiki-wide graph for a page nobody had ever
    linked to. Fixing masking without asserting here would leave the claim
    that this reaches the graph untested."""
    storage.write_page("Doc.md", "- example:\n\n        [[Ghost]]\n\nreal [[Real]]\n", author="alice")
    storage.write_page("Real.md", "x\n", author="alice")

    graph = storage.get_link_graph()

    assert graph.unresolved == [], "no phantom node for a link that only renders as code"
    assert [(edge.source, edge.target) for edge in graph.edges] == [("Doc.md", "Real.md")]


def test_backlinks_ignore_a_link_that_only_renders_as_code_in_a_list(storage: LocalFileStorage) -> None:
    """The same claim on the other consumer. A page quoting `[[Real]]` inside
    an indented example is not linking to it, and `Real.md`'s backlink list
    said otherwise."""
    storage.write_page("Quoting.md", "- example:\n\n        [[Real]]\n", author="alice")
    storage.write_page("Linking.md", "real [[Real]]\n", author="alice")
    storage.write_page("Real.md", "x\n", author="alice")

    assert storage.get_backlinks("Real.md") == ["Linking.md"]
