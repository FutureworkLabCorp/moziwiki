"""Direct storage-layer tests for get_link_graph — the wiki-wide node/edge
graph behind the graph view, computed on the fly like backlinks/recent-changes
(see test_backlinks_and_recent_changes.py for that pattern)."""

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
    assert graph.unresolved == ["missing"]
    assert GraphEdge(source="world.md", target="missing") in graph.edges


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
