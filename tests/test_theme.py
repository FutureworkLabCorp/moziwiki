import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jinja2 import TemplateNotFound, TemplateSyntaxError, UndefinedError
from pydantic import ValidationError

from moziwiki import templating
from moziwiki.config import Settings, get_settings
from moziwiki.main import app
from moziwiki.storage.local import LocalFileStorage

SCREENS = (
    "/wiki",
    "/wiki/Home",
    "/wiki/Home/edit",
    "/wiki/Missing",
    "/recent-changes-page",
    "/wiki?action=fullsearch&value=x",
)


@pytest.fixture
def theme(tmp_path: Path):
    """Puts a theme made of `files` in use."""
    loader, css_url = templating.env.loader, templating.env.globals["theme_css_url"]

    def _use(files: dict[str, str]) -> Path:
        folder = tmp_path / "theme"
        for name, text in files.items():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(text)
        templating.use_theme(folder, LocalFileStorage(tmp_path / "wiki"))
        return folder

    yield _use
    templating.env.loader = loader
    templating.env.globals["theme_css_url"] = css_url


def test_a_theme_fills_the_shell_of_every_screen(client: TestClient, theme):
    client.put("/pages/Home.md", json={"content": "# Home\n"})
    theme(
        {
            "base.html": '{% extends "default/base.html" %}'
            '{% block theme_head %}<link rel="icon" href="/theme/i.svg">{% endblock %}'
            "{% block wordmark %}<b>Our wiki</b>{% endblock %}"
            '{% block nav %}{{ super() }}<a href="/wiki/Help">Help</a>{% endblock %}'
            "{% block sidebar %}<aside>{{ super() }}</aside>{% endblock %}"
            "{% block footer %}<footer>{{ title }}</footer>{% endblock %}"
        }
    )
    for screen in SCREENS:
        page = client.get(screen).text
        for part in ('href="/theme/i.svg"', "<b>Our wiki</b>", ">Graph</a><a href", '<aside><nav class="sidebar"'):
            assert part in page, (screen, part)
        assert "<footer>" in page and 'class="tag"' not in page, screen


def test_a_theme_replaces_the_header_and_can_reuse_its_parts(client: TestClient, theme):
    theme(
        {
            "base.html": '{% extends "default/base.html" %}'
            "{% block header %}<header id=ours>{{ self.nav() }}{{ m.search_form() }}</header>{% endblock %}"
        }
    )
    page = client.get("/wiki").text
    assert "<header id=ours>" in page and "Recent changes" in page and "titlesearch" in page
    assert "site-header" not in page


def test_a_theme_calls_macros(client: TestClient, theme, tmp_path: Path, monkeypatch):
    (tmp_path / "site").mkdir()
    for name, body in {
        "Where": "return f'*{args}* {wiki.path}'",
        "Two": "return 'a\\n\\nb'",
        "Raw": "return '<i>x</i>'",
        "Bad": "raise RuntimeError",
    }.items():
        (tmp_path / "site" / f"{name}.py").write_text(f"def macro(wiki, args):\n    {body}\n")
    settings = Settings(root=tmp_path / "wiki", history_dirname=".srcs", plugin_dir=tmp_path / "site")
    monkeypatch.setattr(templating, "get_settings", lambda: settings)
    client.put("/pages/Home.md", json={"content": "x\n"})
    calls = (
        '1{{ macro("Where", "on") }}2{{ macro("Two") }}3{{ macro("raw") }}4{{ macro("Bad") }}5{{ macro("None", "<") }}6'
    )
    theme({"base.html": '{% extends "default/base.html" %}{% block footer %}' + calls + "{% endblock %}"})
    page = client.get("/wiki/Home").text
    assert "1<em>on</em> Home.md2<p>a</p>\n<p>b</p>\n3&lt;i&gt;x&lt;/i&gt;4" in page
    assert '4<span class="wiki-embed-missing">Bad: this plugin failed' in page
    assert "5&lt;&lt;None(&lt;)&gt;&gt;6" in page
    assert "1<em>on</em>2" in client.get("/all-pages").text  # a screen about no page
    assert "123456" in templating.error_response(500, "").body.decode()  # a storage that cannot be read


def test_a_macro_in_a_theme_gives_what_it_gives_in_a_page(client: TestClient, theme, tmp_path: Path, monkeypatch):
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "Notice.py").write_text(
        "def macro(wiki, args):\n    return wiki.storage.read_page('Notice.md').content\n"
        "def action(wiki, params):\n    return macro(wiki, '')\n"
    )
    settings = Settings(root=tmp_path / "wiki", history_dirname=".srcs", plugin_dir=tmp_path / "site")
    monkeypatch.setattr(templating, "get_settings", lambda: settings)
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    client.put("/pages/Guide.md", json={"content": "---\naliases: [Handbook]\n---\nx\n"})
    notice = "## News\n\n[[Handbook]] ![[logo.png]] ![l](logo.png) [r](report.pdf)\n"
    client.put("/pages/Notice.md", json={"content": notice})
    client.put("/pages/Home.md", json={"content": "## News\n\n<<Notice()>>\n"})
    (tmp_path / "wiki" / "images").mkdir()
    for name in ("logo.png", "report.pdf"):
        (tmp_path / "wiki" / "images" / name).write_bytes(b"x")
    theme(
        {
            "base.html": '{% extends "default/base.html" %}'
            '{% block sidebar %}<nav>{{ macro("Notice") }}{{ macro("RecentChanges", 1) }}</nav>{% endblock %}'
        }
    )
    page = client.get("/wiki/Home").text
    shell, article = page.split("<nav>")[1].split("</nav>")[0], page.split("<article")[1].split("</article>")[0]
    action = client.get("/wiki/Home?action=Notice").text.split("<article>")[1].split("</article>")[0]
    for html in (shell, article, action):
        assert 'href="/wiki/Guide"' in html and "wikilink-new" not in html
        assert html.count('src="/assets/images/logo.png"') == 2 and 'href="/assets/images/report.pdf"' in html
    # The page's own heading keeps the anchor its links use, though the sidebar comes first.
    assert '<h2 id="news">' in article and '<h2 id="news">' not in shell
    assert "this plugin failed" not in shell and shell.count("<li>") == 1


def test_a_theme_with_its_own_sidebar_still_remembers_closed_folders(client: TestClient, theme):
    block = '{% block sidebar %}<nav class="sidebar">{{ macro("PageTree") }}</nav>{% endblock %}'
    theme({"base.html": '{% extends "default/base.html" %}' + block})
    assert "wiki:sidebar:collapsed" in client.get("/wiki").text


def test_closed_folders_are_remembered_in_a_list_below_the_script():
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    script = """
        let nav = null, later;
        const folder = { open: true, getAttribute: () => "f" };
        globalThis.window = { localStorage: { getItem: () => '["f"]', setItem() {} } };
        globalThis.document = {
          readyState: "loading",
          querySelector: () => nav,
          addEventListener: (event, run) => (later = run),
        };
    """
    script += (templating.TEMPLATE_DIR / "js" / "sidebar.js").read_text()
    script += """
        nav = { querySelectorAll: () => [folder], querySelector: () => null, addEventListener() {} };
        document.readyState = "interactive";
        later();
        console.log(folder.open);
    """
    result = subprocess.run([node, "-e", script], capture_output=True, text=True)  # noqa: S603
    assert result.stdout == "false\n", result.stderr


@pytest.mark.parametrize(("saved", "is_open"), [("", "false"), ("open", "true")])
def test_the_page_list_opens_only_for_a_reader_who_left_it_open(saved, is_open):
    """Showing the page's own folder must not open the list around it, which would then be saved."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    script = f"""
        const box = () => ({{ top: 0, bottom: 0, height: 0 }});
        const nav = {{ addEventListener() {{}} }};
        const pages = {{ tagName: "DETAILS", open: false, parentNode: nav, addEventListener() {{}} }};
        const folder = {{ tagName: "DETAILS", open: true, parentNode: pages, getAttribute: () => "f" }};
        const link = {{ parentNode: folder, getBoundingClientRect: box }};
        const list = {{ getBoundingClientRect: box }};
        const found = {{ ".sidebar-pages": pages, "a.active": link, ".sidebar-pages > .sidebar-tree": list }};
        nav.querySelector = (selector) => found[selector];
        nav.querySelectorAll = () => [folder];
        const stored = {{ "wiki:sidebar:pages": "{saved}", "wiki:sidebar:collapsed": '["f"]' }};
        globalThis.window = {{ localStorage: {{ getItem: (key) => stored[key], setItem() {{}} }} }};
        globalThis.document = {{ readyState: "interactive", querySelector: () => nav }};
    """
    script += (templating.TEMPLATE_DIR / "js" / "sidebar.js").read_text()
    script += "console.log(folder.open, pages.open);"
    result = subprocess.run([node, "-e", script], capture_output=True, text=True)  # noqa: S603
    assert result.stdout == f"true {is_open}\n", result.stderr


def test_every_screen_offers_light_and_dark_and_a_theme_can_move_it(client: TestClient, theme):
    client.put("/pages/Home.md", json={"content": "# Home\n"})
    theme({"static/theme.css": ":root { --accent: red; }"})
    for screen in (*SCREENS, "/graph-page"):
        page = client.get(screen).text
        assert page.count('class="color-scheme"') == 1, screen
        # It reads the stylesheets, so it has to come after the last of them.
        assert page.index("/theme/theme.css") < page.index('"wiki:color-scheme"') < page.index("</head>"), screen
    block = "{% block header %}<header id=ours>{{ self.color_scheme() }}</header>{% endblock %}"
    theme({"base.html": '{% extends "default/base.html" %}' + block})
    assert '<header id=ours><button type="button" class="color-scheme"' in client.get("/wiki").text


def test_the_choice_of_light_or_dark_reaches_every_stylesheet():
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    script = """
        const assert = require("node:assert");
        const rule = (text, cssRules = []) => ({ media: { mediaText: text }, cssRules });
        const wiki = rule("(prefers-color-scheme: dark)");
        const wide = rule("(min-width: 900px)");
        const both = rule("screen and (min-width: 9px) and (prefers-color-scheme:light)");
        const imported = { styleSheet: rule("", [rule("(prefers-color-scheme: dark)")]) };
        const foreign = { media: { mediaText: "" }, get cssRules() { throw new Error("SecurityError"); } };
        const nested = { cssRules: [both] };  // @supports, @layer
        const on = {}, stored = { "wiki:color-scheme": "dark" };
        let blocked = false, redrawn = 0;
        const check = () => { if (blocked) throw new Error("SecurityError"); };
        globalThis.window = {
          localStorage: {
            getItem: (k) => (check(), stored[k] ?? null),
            setItem: (k, v) => (check(), (stored[k] = v)),
            removeItem: (k) => (check(), delete stored[k]),
          },
          addEventListener: (event, run) => (on[event] = run),
          dispatchEvent: () => redrawn++,
        };
        const style = { colorScheme: "light dark" };  // set by a theme
        globalThis.document = {
          documentElement: { style },
          styleSheets: [foreign, rule("", [wiki, wide, nested]), rule("", [imported])],
        };
    """
    script += (templating.TEMPLATE_DIR / "js" / "color_scheme.js").read_text()
    script += """
        const ON = "(min-width: 0px)", OFF = "(max-width: 0px)";
        const late = imported.styleSheet.cssRules[0];
        const state = () => [style.colorScheme, wiki.media.mediaText, late.media.mediaText, both.media.mediaText];
        const DARK = ["dark", ON, ON, "screen and (min-width: 9px) and " + OFF];
        const LIGHT = ["light", OFF, OFF, "screen and (min-width: 9px) and " + ON];
        const AUTO = ["light dark", "(prefers-color-scheme: dark)", "(prefers-color-scheme: dark)",
                      "screen and (min-width: 9px) and (prefers-color-scheme:light)"];
        assert.deepEqual(state(), DARK);  // before the page is drawn
        assert.equal(wide.media.mediaText, "(min-width: 900px)");

        let click, device = "light";
        window.matchMedia = (query) => ({ matches: query.includes(device) });
        const shown = {};
        const button = {
          hidden: true,
          setAttribute: (name, value) => (shown[name] = value),
          addEventListener: (_, run) => (click = run),
        };
        window.wikiColorScheme(button);
        assert.deepEqual([button.hidden, shown["data-scheme"], shown["aria-label"]],
                         [false, "dark", "Color theme: dark"]);
        on.beforeprint();
        assert.deepEqual(state(), LIGHT);
        on.afterprint();
        assert.deepEqual(state(), DARK);

        click();
        assert.deepEqual([state(), stored["wiki:color-scheme"], redrawn], [LIGHT, "light", 1]);
        click();
        assert.deepEqual([state(), stored, shown["data-scheme"]], [AUTO, {}, "auto"]);

        style.colorScheme = "only light";  // nothing is chosen, so it is the theme's to set
        on.pageshow();
        assert.deepEqual([style.colorScheme, redrawn], ["only light", 2]);
        stored["wiki:color-scheme"] = "dark";  // chosen on the page the reader comes back from
        on.pageshow();
        assert.deepEqual([state(), shown["data-scheme"], redrawn], [DARK, "dark", 3]);

        device = "dark";  // the other way round: auto, light, dark
        const order = [0, 1, 2, 3].map(() => (click(), shown["data-scheme"]));
        assert.deepEqual(order, ["auto", "light", "dark", "auto"]);

        blocked = true;
        click();
        on.afterprint();
        assert.deepEqual(state(), LIGHT);
    """
    result = subprocess.run([node, "-e", script], capture_output=True, text=True)  # noqa: S603
    assert result.returncode == 0, result.stderr


def test_diagrams_are_drawn_again_from_their_source_in_the_chosen_colours():
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    script = """
        const assert = require("node:assert");
        let redraw, theme;
        const attributes = new Set();
        const pre = {
          textContent: "graph LR",
          hasAttribute: (name) => attributes.has(name),
          removeAttribute: (name) => attributes.delete(name),
        };
        const content = { querySelectorAll: (css) => (css === "pre.mermaid" || attributes.size ? [pre] : []) };
        const style = { colorScheme: "light dark" };  // a theme's, so the device decides
        globalThis.window = { matchMedia: () => ({ matches: true }), addEventListener: (_, run) => (redraw = run) };
        globalThis.document = { documentElement: { style }, getElementById: () => content };
        globalThis.mermaid = {
          initialize: (options) => (theme = options.theme),
          run() {
            if (!attributes.has("data-processed")) pre.textContent = theme + " of " + pre.textContent;
            attributes.add("data-processed");
          },
        };
    """
    script += (templating.TEMPLATE_DIR / "js" / "mermaid_init.js").read_text()
    script += """
        assert.equal(pre.textContent, "dark of graph LR");
        style.colorScheme = "light";
        redraw();
        assert.equal(pre.textContent, "default of graph LR");
    """
    result = subprocess.run([node, "-e", script], capture_output=True, text=True)  # noqa: S603
    assert result.returncode == 0, result.stderr


def test_a_theme_replaces_one_screen(client: TestClient, theme):
    theme({"missing_page.html": '{% extends "base.html" %}{% block body %}Nothing at {{ path }}{% endblock %}'})
    assert "Nothing at &lt;b&gt;.md" in client.get("/wiki/<b>").text  # escaped, as in the built-in templates
    assert "All pages (0)" in client.get("/wiki").text


def test_the_theme_stylesheet_comes_after_the_wikis_and_follows_an_edit(client: TestClient, theme):
    assert "/theme/" not in client.get("/wiki").text
    css = theme({"static/theme.css": ":root { --accent: red; }"}) / "static" / "theme.css"
    page = client.get("/wiki").text
    assert page.index(templating.CSS_URL) < page.index("/theme/theme.css?v=") < page.index("</head>")
    os.utime(css, ns=(1, 1))
    assert "/theme/theme.css?v=1" in client.get("/wiki").text
    css.unlink()
    assert "/theme/" not in client.get("/wiki").text


@pytest.mark.parametrize(
    ("name", "text", "error"),
    [
        ("search.html", "{% if %}", TemplateSyntaxError),
        ("base.html", '{% extends "default/bse.html" %}', TemplateNotFound),
        ("base.html", '{% extends "default/base.html" %}{% block sidebar %}{{ typo }}{% endblock %}', UndefinedError),
    ],
)
def test_a_broken_theme_is_refused(theme, name, text, error):
    with pytest.raises(error):
        theme({name: text})


def test_files_an_editor_leaves_behind_do_not_stop_a_theme(client: TestClient, theme, tmp_path: Path):
    (tmp_path / "theme").mkdir()
    (tmp_path / "theme" / "._base.html").write_bytes(b"\x00\xff")
    (tmp_path / "theme" / ".#base.html").symlink_to("me@host.1")
    theme({"base.html": '{% extends "default/base.html" %}{% block footer %}ours{% endblock %}'})
    assert "ours" in client.get("/wiki").text


def test_the_theme_stylesheet_comes_after_the_office_one(client: TestClient, theme, tmp_path: Path):
    client.put("/pages/Home.md", json={"content": "![[report.xlsx]]\n"})
    (tmp_path / "wiki" / "report.xlsx").write_bytes(b"x")
    theme({"static/theme.css": ".office-preview-head { color: red; }"})
    for screen in ("/wiki/Home", "/wiki/Home/edit"):
        page = client.get(screen).text
        assert page.index(str(templating.env.globals["OFFICE_CSS"])) < page.index("/theme/theme.css?v="), screen


def test_theme_dir_must_be_a_folder_outside_the_wiki(tmp_path: Path):
    root = tmp_path / "wiki"
    (root / "theme").mkdir(parents=True)
    (tmp_path / "link").symlink_to(root / "theme")
    for folder in (root, root / "theme", tmp_path / "link", tmp_path / "missing"):
        with pytest.raises(ValidationError, match="WIKI_THEME_DIR"):
            Settings(root=root, theme_dir=folder)
    assert Settings(root=root, theme_dir="").theme_dir is None


def test_the_server_serves_only_the_static_part_of_a_theme(tmp_path: Path):
    (tmp_path / "theme" / "static").mkdir(parents=True)
    (tmp_path / "theme" / "static" / "theme.css").write_text("body { color: red }")
    (tmp_path / "theme" / "base.html").write_text('{% extends "default/base.html" %}')
    code = (
        "from fastapi.testclient import TestClient\n"
        "from moziwiki.main import app\n"
        "client = TestClient(app)\n"
        "assert client.get('/theme/theme.css').text == 'body { color: red }'\n"
        "assert '/theme/theme.css?v=' in client.get('/wiki').text\n"
        "for path in ('base.html', '..%2Fbase.html', '%2e%2e/base.html'):\n"
        "    assert client.get('/theme/' + path).status_code == 404, path\n"
    )
    env = {**os.environ, "WIKI_ROOT": str(tmp_path / "wiki"), "WIKI_THEME_DIR": str(tmp_path / "theme")}
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
