import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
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


def test_title_index_takes_a_hangul_initial(show):
    html = show("<<TitleIndex(ㄱ)>>")
    assert "강릉" in html and "까치" not in html and "_x" not in html


def test_decomposed_hangul_names_are_found_and_sorted(tmp_path: Path):
    gangneung = unicodedata.normalize("NFD", "강릉")
    for name in (gangneung, "가방", "강릉시"):
        (tmp_path / f"{name}.md").write_text("x\n")
    wiki = plugins.Wiki(LocalFileStorage(tmp_path), "", plugins.load())
    html = render.render_page_html("<<PageList(강릉)>>", [], embed=render.embed_context(None, None, wiki))
    assert html.count("<li>") == 2
    html = render.render_page_html("<<TitleIndex()>>", [], embed=render.embed_context(None, None, wiki))
    assert html.index(">가방<") < html.index(f">{gangneung}<") < html.index(">강릉시<")


def test_page_tree_in_a_page(show):
    html = show("<<PageTree()>>")
    assert "Pages (8)" in html
    assert '<li class="front"><a class="active" aria-current="page" href="/wiki/Home">Home</a></li>' in html


def test_page_tree_finds_the_page_under_its_other_spelling(tmp_path: Path):
    (tmp_path / f"{unicodedata.normalize('NFD', '강릉')}.md").write_text("x\n")
    wiki = plugins.Wiki(LocalFileStorage(tmp_path), "강릉.md", plugins.load())
    assert 'aria-current="page"' in wiki.run("PageTree", "macro", "", str)


@pytest.mark.parametrize(
    ("html", "inside"),
    [
        ("<p>a</p>\n", "a"),
        ("<p>a</p>\n<p>b</p>\n", None),
        ('<p>a</p>\n<p class="n">b</p>\n', None),
        ("<ul></ul>\n", None),
        ("", None),
    ],
)
def test_unwrap_takes_one_paragraph_only(html, inside):
    assert plugins.unwrap(html) == (html if inside is None else inside)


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
    assert "<td>x, y</td>" in show('```table\nname, note\nA, "x, y"\n```\n')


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
    assert html.startswith('<p><span class="wiki-embed-missing">Bad: this plugin failed')
    assert html.endswith("<pre><code>a &lt;b&gt;\n</code></pre>\n")


def test_a_plugin_that_cannot_be_loaded_is_left_out(show, caplog):
    with caplog.at_level(logging.ERROR):
        assert "&lt;&lt;Broken()&gt;&gt;" in show("<<Broken()>>", Broken="def macro(:\n")
    assert "could not be loaded" in caplog.text


def test_a_list_in_the_middle_of_a_line_is_refused(show):
    html = show("see <<PageList()>> here")
    assert "in a paragraph of its own" in html and "<ul>" not in html


@pytest.mark.parametrize(
    "text",
    [
        "> <<PageList(plan)>>",
        "> [!note]\n> text\n>\n> <<PageList(plan)>>",
        "- <<PageList(plan)>>\n- x",
        "- a\n\n  <<PageList(plan)>>",
        "> <<PageCount()>>\n> <<PageList(plan)>>",
        "> <<PageCount()>>  \n> <<PageList(plan)>>",
        "> %%memo%%\n> <<PageList(plan)>>",
        "> %%memo%% <<PageList(plan)>>",
        "> <<PageList(plan)>> <!-- memo -->",
        "> <<PageList(plan)>>\n> %%memo%%\n> <<PageList(plan)>>",
    ],
)
def test_a_list_alone_in_a_quote_or_an_item(show, text):
    html = show(text)
    assert "/wiki/Plan-B" in html and "of its own" not in html
    assert not re.search(r"<p>[^<]*<ul>", html)


@pytest.mark.parametrize("call", ["<<PageCount()>>", "<<PageList(plan)>>"])
def test_a_block_id_after_a_call_stays(show, call):
    assert show(f"{call} ^here\n").count('id="here"') == 1
    assert show(f"> {call} ^here\n").count('id="here"') == 1
    html = show(f"%%memo%%\n{call} ^here\n")
    assert html.count('id="here"') == 1 and "of its own" not in html


def test_calls_that_share_a_line_stay_on_it(show):
    assert show("<<PageCount()>><<PageCount()>>") == "<p>88</p>\n"


def test_a_plugin_named_in_hangul(show):
    source = "def macro(wiki, args):\n    return args\n"
    assert show("<<공지(내일)>>", **{"공지": source}) == "<p>내일</p>\n"
    assert show("<<공지(내일)>>", **{unicodedata.normalize("NFD", "공지"): source}) == "<p>내일</p>\n"


def test_a_diff_compares_the_calls_and_not_their_answers(client: TestClient):
    client.put("/pages/P.md", json={"content": "<<PageList(a)>>\n"})
    client.put("/pages/P.md", json={"content": "<<PageList(b)>>\n"}, headers={"If-Match": "*"})
    html = client.get("/wiki/P?action=diff&rev=1.0&rev2=1.1").text
    assert '&lt;&lt;PageList(<del data-diff="del">a</del><ins data-diff="ins">b</ins>)&gt;&gt;' in html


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


@pytest.mark.parametrize(
    ("name", "groups"),
    [("plan_c", ["plan…"]), ("Notes-B", ["…B"]), ("PlanB", ["Plan…", "…B"]), ("none", []), ("-", [])],
)
def test_like_pages(show, name, groups):
    html = show(f"<<LikePages({name})>>")
    assert re.findall("<strong>(.*?)</strong>", html) == groups
    assert html.count("/wiki/Plan-B") == len(groups)
    assert ("No such pages." in html) == (not groups)


@pytest.fixture
def site(client: TestClient, tmp_path: Path):
    """The client of a wiki with these plugins of its own."""
    (tmp_path / "site").mkdir()
    for name, body in {
        "Say": "return f'**{params.get(\"value\")}** on {wiki.path} at {wiki.site}'",
        "Html": "return Markup('<b>{}</b>').format(wiki.path)",
        "Text": "return Response('plain', media_type='text/plain', status_code=202)",
        "Bad": "raise RuntimeError",
        "raw": "return 'not me'",
    }.items():
        (tmp_path / "site" / f"{name}.py").write_text(
            f"from fastapi import Response\nfrom markupsafe import Markup\ndef action(wiki, params):\n    {body}\n"
        )
    settings = Settings(root=tmp_path / "wiki", history_dirname=".srcs", plugin_dir=tmp_path / "site")
    app.dependency_overrides[get_settings] = lambda: settings
    client.put("/pages/P.md", json={"content": "body of P\n"})
    return client


def test_an_action_answers_in_the_wikis_shell(site: TestClient):
    page = site.get("/wiki/P?action=say&value=<i>hi</i>").text
    assert "<strong>&lt;i&gt;hi&lt;/i&gt;</strong> on P.md at" in page and "http://testserver/" in page
    assert "<h1>say: P</h1>" in page and 'class="sidebar"' in page and "body of P" not in page
    assert "<b>P.md</b>" in site.get("/wiki/P?action=Html").text
    assert "<b>&lt;x&gt;.md</b>" in site.get("/wiki/<x>?action=Html").text  # a page that does not exist


def test_an_action_may_answer_for_itself(site: TestClient):
    answer = site.get("/wiki/P?action=Text")
    assert (answer.status_code, answer.text, answer.headers["content-type"]) == (
        202,
        "plain",
        "text/plain; charset=utf-8",
    )


def test_a_failing_action_is_an_error_page(site: TestClient, caplog):
    answer = site.get("/wiki/P?action=Bad")
    assert answer.status_code == 500 and "Bad: this action failed" in answer.text and 'class="sidebar"' in answer.text
    assert "RuntimeError" in caplog.text


def test_the_wikis_own_actions_and_unknown_ones(site: TestClient):
    assert "not me" not in site.get("/wiki/P?action=raw").text
    for name in ("nothing", "PageCount"):  # a plugin without an `action` is no action
        assert "body of P" in site.get(f"/wiki/P?action={name}").text
    assert site.post("/wiki/P?action=say").status_code == 405


def test_an_action_may_be_asked_of_no_page(site: TestClient):
    page = site.get("/wiki?action=say&value=hi").text
    assert "<strong>hi</strong> on " in page and "<h1>say</h1>" in page and "Back to" not in page
    site.put("/pages/Home.md", json={"content": "the front page\n"})
    for name in ("nothing", "PageCount", "raw"):
        assert "the front page" in site.get(f"/wiki?action={name}").text


def test_title_search_in_a_page(show):
    html = show("<<TitleSearch(ㄱㄹ)>>\n\n<<TitleSearch(nowhere)>>\n")
    assert "강릉</a>" in html and "Plan-B" not in html and "No such pages." in html


def test_a_sites_own_search_answers_the_header(site: TestClient, tmp_path: Path):
    plugins.load.cache_clear()
    (tmp_path / "site" / "TitleSearch.py").write_text("def action(wiki, params):\n    return 'my own search'\n")
    assert "my own search" in site.get("/wiki?action=titlesearch&value=x").text
    plugins.load.cache_clear()


def test_like_pages_of_the_page_being_shown(client: TestClient):
    for name in ("Plan-A", "Plan-B", "sub/Plan-C", "Other"):
        client.put(f"/pages/{name}.md", json={"content": "x\n"})
    article = client.get("/wiki/Plan-A?action=LikePages").text.split("<article>")[1].split("</article>")[0]
    assert "Plan-B" in article and "Plan-C" in article and "Plan-A" not in article and "Other" not in article


def test_rss(client: TestClient, tmp_path: Path):
    client.put("/pages/A & B.md", json={"content": "x\n", "message": "<b>one</b>"}, headers={"X-Wiki-Author": "me"})
    client.put("/pages/강릉.md", json={"content": "x\n"})
    (tmp_path / "wiki" / "unsaved.md").write_text("x\n")
    answer = client.get("/wiki/Home?action=Rss")
    assert answer.headers["content-type"] == "application/rss+xml"
    items = ET.fromstring(answer.content).findall("channel/item")  # noqa: S314 -- our own feed
    assert [item.findtext("title") for item in items] == ["강릉", "A & B"]
    assert items[1].findtext("link") == "http://testserver/wiki/A%20%26%20B"
    assert items[1].findtext("description") == "me: &lt;b&gt;one&lt;/b&gt;"  # HTML to a feed reader
    assert abs(parsedate_to_datetime(items[1].findtext("pubDate") or "").timestamp() - time.time()) < 60
