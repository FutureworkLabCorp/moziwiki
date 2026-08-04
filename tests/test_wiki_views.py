"""HTTP-level tests for the new wiki-completion surface: /recent-changes,
/pages/{path}/backlinks, PageRead.links, and the server-rendered /wiki, /tags,
/assets views (docs/POC_SPEC.md)."""

from urllib.parse import quote


def test_page_read_includes_resolved_links(client):
    client.put("/pages/notes/hello.md", json={"content": "hi\n"})
    resp = client.put("/pages/world.md", json={"content": "See [[hello]] and [[missing]].\n"})
    assert resp.status_code == 201
    assert resp.json()["links"] == ["notes/hello.md"]  # unresolved "missing" is omitted


def test_backlinks_endpoint(client):
    client.put("/pages/notes/hello.md", json={"content": "hi\n"})
    client.put("/pages/world.md", json={"content": "See [[hello]].\n"})

    resp = client.get("/pages/notes/hello.md/backlinks")
    assert resp.status_code == 200
    assert resp.json() == ["world.md"]


def test_backlinks_endpoint_works_for_missing_page(client):
    # No PageNotFoundError expected -- see pages.py's get_backlinks comment.
    resp = client.get("/pages/never-created.md/backlinks")
    assert resp.status_code == 200
    assert resp.json() == []


def test_recent_changes_endpoint(client):
    client.put("/pages/a.md", json={"content": "a\n"})
    client.put("/pages/b.md", json={"content": "b\n"})

    resp = client.get("/recent-changes")
    assert resp.status_code == 200
    paths = [c["path"] for c in resp.json()]
    assert paths == ["b.md", "a.md"]


def test_recent_changes_respects_limit(client):
    for name in ("a", "b", "c"):
        client.put(f"/pages/{name}.md", json={"content": name})
    resp = client.get("/recent-changes", params={"limit": 2})
    assert len(resp.json()) == 2


def test_graph_endpoint(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    client.put("/pages/world.md", json={"content": "See [[hello]] and [[missing]].\n"})

    resp = client.get("/graph")
    assert resp.status_code == 200
    body = resp.json()
    assert sorted(body["nodes"]) == ["hello.md", "world.md"]
    assert body["unresolved"] == ["missing"]
    assert {"source": "world.md", "target": "hello.md"} in body["edges"]
    assert {"source": "world.md", "target": "missing"} in body["edges"]


# -- HTML views ---------------------------------------------------------------


def test_wiki_list_view(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/wiki")
    assert resp.status_code == 200
    assert "hello.md" in resp.text


def test_wiki_page_view_renders_markdown(client):
    client.put("/pages/hello.md", json={"content": "# Title\n\nSome **bold** text.\n"})
    resp = client.get("/wiki/hello.md")
    assert resp.status_code == 200
    assert "<h1" in resp.text
    assert "<strong>bold</strong>" in resp.text


def test_wiki_page_view_missing_page_is_friendly_404(client):
    resp = client.get("/wiki/nope.md")
    assert resp.status_code == 404
    assert "Create this page" in resp.text


def test_wiki_page_view_strips_frontmatter_from_render(client):
    client.put("/pages/hello.md", json={"content": "---\ntitle: Hi\n---\n# Body\n"})
    resp = client.get("/wiki/hello.md")
    assert "title: Hi" not in resp.text
    assert "<h1" in resp.text


def test_wiki_page_view_includes_katex_only_when_page_uses_math(client):
    client.put("/pages/math.md", json={"content": "Einstein: $E=mc^2$.\n"})
    client.put("/pages/plain.md", json={"content": "no math here\n"})

    with_math = client.get("/wiki/math.md")
    without_math = client.get("/wiki/plain.md")

    assert "katex.min.js" in with_math.text
    assert "katex.min.js" not in without_math.text


def test_wiki_page_view_katex_detection_is_not_spoofable_by_literal_text(client):
    # views.py detects math by checking the rendered HTML for the literal
    # string 'class="math"' (the CSS class mistune's own math plugin emits)
    # rather than re-scanning the raw markdown for $ delimiters. That's
    # only safe because escape=True (see render.py's BlockRefHTMLRenderer)
    # HTML-escapes '"' on every text-bearing render path, so a page author
    # typing the literal text `class="math"` as prose can never make that
    # exact substring appear unescaped in the output. Pin it.
    client.put("/pages/spoof.md", json={"content": 'Just talking about class="math" in prose, no real math.\n'})
    resp = client.get("/wiki/spoof.md")
    assert "katex.min.js" not in resp.text


def test_wiki_page_view_renders_block_reference_id_and_link(client):
    client.put("/pages/target.md", json={"content": "Important note. ^myblock\n"})
    client.put("/pages/source.md", json={"content": "See [[target#^myblock]].\n"})

    target_resp = client.get("/wiki/target.md")
    source_resp = client.get("/wiki/source.md")

    assert 'id="myblock"' in target_resp.text
    assert 'href="/wiki/target.md#myblock"' in source_resp.text


def test_wiki_edit_view_prefills_existing_content(client):
    client.put("/pages/hello.md", json={"content": "existing content\n"})
    resp = client.get("/wiki/hello.md/edit")
    assert resp.status_code == 200
    assert "existing content" in resp.text


def test_wiki_edit_view_works_for_new_page(client):
    resp = client.get("/wiki/brand-new.md/edit")
    assert resp.status_code == 200


def test_wiki_history_view_and_diff(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    client.put("/pages/hello.md", json={"content": "v1\nv2\n"})
    resp = client.get("/wiki/hello.md/history", params={"a": "1.0", "b": "1.1"})
    assert resp.status_code == 200
    assert "v2" in resp.text


def test_wiki_version_view(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    client.put("/pages/hello.md", json={"content": "v2\n"})
    resp = client.get("/wiki/hello.md/versions/1.0")
    assert resp.status_code == 200
    assert "v1" in resp.text


def test_tag_index_view(client):
    client.put("/pages/hello.md", json={"content": "#greeting hi\n"})
    client.put("/pages/other.md", json={"content": "no tags here\n"})
    resp = client.get("/tags/greeting")
    assert resp.status_code == 200
    assert "hello.md" in resp.text
    assert "other.md" not in resp.text


def test_recent_changes_page_view(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/recent-changes-page")
    assert resp.status_code == 200
    assert "hello.md" in resp.text


def test_graph_page_view_embeds_node_and_edge_data(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    client.put("/pages/world.md", json={"content": "See [[hello]] and [[missing]].\n"})

    resp = client.get("/graph-page")
    assert resp.status_code == 200
    assert '<svg id="graph-svg"' in resp.text
    assert "hello.md" in resp.text
    assert "missing" in resp.text


def test_graph_page_view_empty_wiki_does_not_error(client):
    resp = client.get("/graph-page")
    assert resp.status_code == 200
    assert '<svg id="graph-svg"' in resp.text


def test_graph_page_view_escapes_page_path_for_script_embedding(client):
    # Same XSS concern json_for_script exists for on the edit page (see its
    # docstring): a page path is otherwise-unrestricted text that could
    # contain "</script>" and break out of the inline <script> block this
    # view embeds GRAPH_DATA in.
    path = "weird</script><img src=x onerror=alert(1)>.md"
    client.put(f"/pages/{quote(path)}", json={"content": "hi\n"})

    resp = client.get("/graph-page")
    assert resp.status_code == 200
    assert "</script><img" not in resp.text


def test_asset_not_found_is_404(client):
    resp = client.get("/assets/missing.png")
    assert resp.status_code == 404


def test_asset_serves_existing_file(client, tmp_path):
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    resp = client.get("/assets/photo.png")
    assert resp.status_code == 200
    assert resp.content == b"fake png bytes"


def test_asset_traversal_is_rejected(client):
    resp = client.get("/assets/..%2Fsecret.txt")
    assert resp.status_code == 400


def test_asset_cannot_reach_history_dir(client):
    client.put("/pages/photo.md", json={"content": "not an image, just checking .srcs exists\n"})
    resp = client.get("/assets/.srcs/photo.md.srcs")
    assert resp.status_code == 400


# -- routing-collision regressions for the HTML router (same bug class as the
#    GPC-188 review's /versions/{version} finding, now checked for /wiki too) --


def test_wiki_view_not_hijacked_by_versions_suffix_route(client):
    client.put("/pages/docs/versions/1.0.md", json={"content": "real page\n"})
    resp = client.get("/wiki/docs/versions/1.0.md")
    assert resp.status_code == 200
    assert "real page" in resp.text


def test_wiki_view_not_hijacked_by_edit_or_history_suffix_routes(client):
    client.put("/pages/notes/edit/plan.md", json={"content": "plan content\n"})
    resp = client.get("/wiki/notes/edit/plan.md")
    assert resp.status_code == 200
    assert "plan content" in resp.text

    client.put("/pages/notes/history/log.md", json={"content": "log content\n"})
    resp = client.get("/wiki/notes/history/log.md")
    assert resp.status_code == 200
    assert "log content" in resp.text
