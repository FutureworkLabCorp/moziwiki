import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from moziwiki import markup, plugins, render
from moziwiki.config import Settings, get_settings
from moziwiki.main import app
from moziwiki.storage.local import LocalFileStorage

PAGES = ["Home.md", "apple.md", "Zoo.md", "1st.md", "강릉.md", "까치.md", "Plan-B.md", "_x.md"]


@pytest.fixture
def show(tmp_path: Path):
    """Renders markdown on `Home`, with `site` as the site's plugin files."""

    def _show(text: str, **site: str) -> str:
        root, folder = tmp_path / "wiki", tmp_path / "site"
        for path in PAGES:
            (root / path).parent.mkdir(exist_ok=True)
            (root / path).write_text("text\n")
        folder.mkdir(exist_ok=True)
        for name, source in site.items():
            (folder / f"{name}.py").write_text(source)
        plugins.load.cache_clear()
        storage = LocalFileStorage(root)
        wiki = plugins.Wiki(storage, "Home.md", plugins.load(folder))
        return render.render_page_html(text, PAGES, embed=render.embed_context(None, None, wiki))

    yield _show
    plugins.load.cache_clear()


def test_title_index_groups_pages_by_first_letter(show):
    html = show("<<TitleIndex()>>")
    keys = ["1", "A", "H", "P", "Z", "가", "까", "Others"]
    assert [key for key in keys if f'<h3 id="index-{key}">{key}</h3>' in html] == keys
    assert [html.index(f'id="index-{key}"') for key in keys] == sorted(html.index(f'id="index-{key}"') for key in keys)
    assert '<a class="wikilink" href="/wiki/Plan-B">Plan-B</a>' in html


@pytest.mark.parametrize("name", ["강릉", "\u1100\u1161\u11bc"], ids=["composed", "decomposed"])
def test_title_index_of_one_letter(show, name):
    html = show(f"<<TitleIndex({name})>>")
    assert "강릉" in html
    assert "까치" not in html and "apple" not in html


def test_page_list_and_count(show):
    html = show("There are <<PageCount()>> pages.\n\n<<PageList(plan)>>\n\n<<PageList(none)>>\n")
    assert "<p>There are 8 pages.</p>" in html
    assert html.count("<li>") == 1 and "/wiki/Plan-B" in html
    assert "<p>No such pages.</p>" in html


def test_recent_changes_by_day(client: TestClient):
    for name in ("One", "Two"):
        client.put(f"/pages/{name}.md", json={"content": "x\n", "message": f"<b>{name}</b>\nmore"})
    page = client.get("/wiki/One").text
    assert "RecentChanges" not in page
    html = client.post("/preview", json={"content": "<<RecentChanges(1)>>"}).json()["html"]
    assert html.count("<li>") == 1 and html.count("<strong>20") == 1
    assert "&lt;b&gt;Two&lt;/b&gt;" in html and "more" not in html


def test_table_fence(show):
    html = show('```table\nname,note\nA,"x, <b>y</b>"\n```\n')
    assert "<th>name</th>" in html
    assert "<td>x, &lt;b&gt;y&lt;/b&gt;</td>" in html


@pytest.mark.parametrize(
    "text",
    ["`<<PageCount()>>`", "```\n<<PageCount()>>\n```", "\\<<PageCount()>>", "<<PageCount>>", "<<NoSuch(a *b*)>>"],
)
def test_what_is_no_call_stays_text(show, text):
    assert "&lt;&lt;" in show(text) and ">8<" not in show(text) and "<em>" not in show(text)


def test_without_a_wiki_macros_stay_text():
    assert render.render_page_html("<<PageCount()>>\n\nn <<PageCount()>>\n", []) == (
        "<p>&lt;&lt;PageCount()&gt;&gt;</p>\n<p>n &lt;&lt;PageCount()&gt;&gt;</p>\n"
    )


def test_a_site_plugin_replaces_a_builtin_one(show):
    assert show("<<pagecount()>>", PageCount="def macro(wiki, args):\n    return 'mine'\n") == "<p>mine</p>\n"


def test_text_is_markdown_and_never_html_or_another_call(show):
    source = "def macro(wiki, args):\n    return '**b** [[apple]] <script>x</script> <<Say()>>'\n"
    html = show("<<Say()>>", Say=source)
    assert "<strong>b</strong>" in html and 'href="/wiki/apple"' in html
    assert "<script>" not in html and "&lt;&lt;Say()&gt;&gt;" in html


def test_a_failing_plugin_leaves_the_page_alone(show, caplog):
    with caplog.at_level(logging.ERROR):
        html = show("before\n\n<<Boom()>>\n\nafter", Boom="def macro(wiki, args):\n    return open('/no/such')\n")
    assert "<p>before</p>" in html and "<p>after</p>" in html and "this plugin failed" in html
    assert "/no/such" not in html and "/no/such" in caplog.text


def test_a_failing_fence_still_shows_its_text(show):
    html = show("```Bad\na <b>\n```", Bad="def processor(wiki, text):\n    return 1 / 0\n")
    assert "this plugin failed" in html and "<pre><code>a &lt;b&gt;\n</code></pre>" in html


def test_a_plugin_that_cannot_be_loaded_is_left_out(show, caplog):
    with caplog.at_level(logging.ERROR):
        assert "&lt;&lt;Broken()&gt;&gt;" in show("<<Broken()>>", Broken="def macro(:\n")
    assert "could not be loaded" in caplog.text


def test_a_list_in_the_middle_of_a_line_is_refused(show):
    html = show("see <<PageList()>> here")
    assert "on a line of its own" in html and "<ul>" not in html


def test_calls_per_page_are_limited(show):
    html = show("<<PageCount()>>\n" * (plugins._MAX_CALLS + 5))
    assert html.count("<p>8</p>") == plugins._MAX_CALLS
    assert html.count("calls more than") == 5


def test_an_embedded_page_runs_its_macros(client: TestClient):
    client.put("/pages/Part.md", json={"content": "n = <<PageCount()>>\n"})
    client.put("/pages/Whole.md", json={"content": "![[Part]]\n"})
    assert "n = 2" in client.get("/wiki/Whole").text


@pytest.mark.parametrize("text", ["x <<Say(a #tag [[Link]])>> y", "<<Say(a #tag [[Link]] [t](Page))>>"])
def test_what_a_call_holds_is_no_link_or_tag(text):
    assert markup.extract_tags(text) == set() and markup.extract_wikilinks(text) == []
    assert "<a" not in render.render_page_html(text, [])


def test_a_call_on_its_own_line_ends_the_paragraph_for_both_readers():
    text = "%%\n<<Say()>>\n%% [[Link]]\n"
    assert 'href="/wiki/Link' in render.render_page_html(text, [])
    assert [link.target for link in markup.extract_wikilinks(text)] == ["Link"]


def test_plugin_dir_must_be_a_folder_outside_the_wiki(tmp_path: Path):
    root = tmp_path / "wiki"
    (root / "plugin").mkdir(parents=True)
    (tmp_path / "link").symlink_to(root / "plugin")
    for folder in (root, root / "plugin", tmp_path / "link", tmp_path / "missing"):
        with pytest.raises(ValidationError, match="WIKI_PLUGIN_DIR"):
            Settings(root=root, plugin_dir=folder)
    assert Settings(root=root, plugin_dir="").plugin_dir is None


def test_site_plugins_are_read_from_the_setting(client: TestClient, tmp_path: Path):
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "Hi.py").write_text("def macro(wiki, args):\n    return f'{args} on {wiki.path}'\n")
    settings = Settings(root=tmp_path / "wiki", history_dirname=".srcs", plugin_dir=tmp_path / "site")
    app.dependency_overrides[get_settings] = lambda: settings
    client.put("/pages/P.md", json={"content": "<<Hi(there)>>\n"})
    assert "<p>there on P.md</p>" in client.get("/wiki/P").text
    preview = client.post("/preview", json={"content": "<<Hi(there)>>", "path": "P.md"})
    assert preview.json()["html"] == "<p>there on P.md</p>\n"
