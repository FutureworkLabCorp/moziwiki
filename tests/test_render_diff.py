"""Changes marked inside the rendered page (render_diff.py, `?action=diff`)."""

import re
from difflib import SequenceMatcher
from html.parser import HTMLParser

import pytest

from moziwiki import render_diff
from moziwiki.render import render_page_html
from moziwiki.render_diff import diff_rendered

_VOID = {"br", "hr", "img", "input"}


class _Reader(HTMLParser):
    """Checks the nesting, and rebuilds the page without what the diff added."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.open: list[tuple[str, str | None]] = []
        self.page: list[str] = []

    def _removed(self) -> bool:
        return any(how == "del" for _, how in self.open)

    def handle_starttag(self, tag, attrs):
        parent = self.open[-1][0] if self.open else ""
        assert (tag == "li") == (parent in ("ul", "ol")), (parent, tag)
        assert (tag == "tr") == (parent in ("thead", "tbody")), (parent, tag)
        assert (tag in ("td", "th")) == (parent == "tr"), (parent, tag)
        how = dict(attrs).get("data-diff")
        added_element = how and tag in ("ins", "div")
        if not self._removed() and how != "del" and not added_element:
            self.page.append(self.get_starttag_text().replace(' data-diff="ins"', ""))
        if tag not in _VOID:
            self.open.append((tag, how))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        removed = self._removed()
        name, how = self.open.pop()
        assert name == tag
        if not removed and not (how and tag in ("ins", "div")):
            self.page.append(f"</{tag}>")

    def handle_data(self, data):
        if not self._removed():
            self.page.append(data)

    def handle_entityref(self, name):
        self.handle_data(f"&{name};")

    def handle_charref(self, name):
        self.handle_data(f"&#{name};")


def _read(html):
    reader = _Reader()
    reader.feed(html)
    reader.close()
    assert reader.open == []
    page = re.sub(r"\s+", "", "".join(reader.page))
    # A list or a table that held only removed blocks is left empty.
    for _ in range(4):
        page = re.sub(r"<(\w+)[^>]*></\1>", "", page)
    return page


def _render(markdown):
    return render_page_html(markdown, ["a.md"], asset_paths=["x.png"])


def _diff(old, new):
    new_html = _render(new)
    diff = diff_rendered(_render(old), new_html)
    assert diff is not None
    assert _read(diff.html) == _read(new_html)
    return diff


def _marks(html, how):
    return re.findall(rf'<{how} data-diff="{how}">(.*?)</{how}>', html)


def test_an_edited_sentence_marks_only_its_words():
    diff = _diff("One small **typo** hre.\n\nSame.\n", "One small **typo** here.\n\nSame.\n")
    assert _marks(diff.html, "del") == ["hre"]
    assert _marks(diff.html, "ins") == ["here"]
    assert "<strong>typo</strong>" in diff.html
    assert diff.changed == pytest.approx(0.1)  # one of the five words in one of the two blocks


def test_a_rewritten_sentence_is_a_removal_and_an_addition():
    diff = _diff("The quick brown fox jumps.\n", "Nothing here is as it was before.\n")
    assert '<p data-diff="ins">Nothing' in diff.html
    assert '<p data-diff="del">The quick' in diff.html


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("- one\n- two\n- three\n", "- one\n- three\n"),
        ("- one\n- two\n", "- one\n- two\n  - under two\n"),
        ("- one\n- two\n", "No list any more.\n"),
        ("text\n\n- one\n- two\n", "text\n"),
        ("| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n", "| a | b |\n|---|---|\n| 3 | 4 |\n"),
        ("| a | b |\n|---|---|\n| 1 | 2 |\n", "| a |\n|---|\n| 1 |\n"),
        ("| a |\n|---|\n| 1 |\n", "- a\n- 1\n"),
        ("> [!note] T\n> body\n", "> quote\n>\n> - item\n"),
        ("```py\nx = 1\n```\n", "```py\nif y:\n    x = 1\n```\n"),
        ("$$\nx\n$$\n\n---\n", "$$\ny\n$$\n"),
        ("text[^1]\n\n[^1]: note\n", "text\n"),
        ("# A\n\n## B\n", "# A\n\n## C\n\n## B\n"),
        ("", "all new\n"),
        ("all gone\n", ""),
    ],
)
def test_the_new_page_is_kept_whole_and_the_html_valid(old, new):
    for a, b in ((old, new), (new, old)):
        assert "data-diff" in _diff(a, b).html


def test_a_removed_list_item_is_shown_as_an_item():
    assert '<li><del data-diff="del">two</del></li>' in _diff("- one\n- two\n- three\n", "- one\n- three\n").html


def test_a_changed_cell_is_marked_in_its_cell():
    table = "| name | state |\n|---|---|\n| parser | {} |\n"
    diff = _diff(table.format("open"), table.format("merged"))
    assert "<td>parser</td>" in diff.html
    assert '<td><del data-diff="del">open</del><ins data-diff="ins">merged</ins></td>' in diff.html


def test_a_new_link_address_and_a_ticked_box_show():
    assert len(_marks(_diff("see [it](http://a.b)\n", "see [it](http://a.c)\n").html, "ins")) == 1
    assert "checked" in _marks(_diff("- [ ] task\n", "- [x] task\n").html, "ins")[0]


def test_joining_two_items_does_not_divide_the_new_one():
    table = "- one\n\n  | a |\n  |---|\n  | x |\n\n"
    _diff(table + "- two\n", table + "  two\n")


def test_what_reads_the_same_has_no_marks():
    assert "data-diff" not in _diff("some *text*\n", "some _text_\n").html


def test_a_diagram_changes_as_a_whole():
    html = _diff("```mermaid\ngraph TD\n```\n", "```mermaid\ngraph LR\n```\n").html
    # The exact opening tag is what loads the script and what it looks for.
    assert '<div data-diff="ins"><pre class="mermaid">graph LR' in html
    assert '<div data-diff="del"><pre class="mermaid">graph TD' in html


def test_a_removed_heading_gives_up_its_id():
    html = _diff("## Same\n\ntext one\n\n## Gone\n", "## Same\n\ntext one\n").html
    assert '<h2 data-diff="del">Gone</h2>' in html


def test_page_text_stays_escaped():
    html = _diff("a <script>x</script> b\n", "a <script>y</script> b\n").html
    assert "<script" not in html and "&lt;script&gt;" in html


def test_a_page_too_large_is_not_compared(monkeypatch):
    monkeypatch.setattr(render_diff, "MAX_HTML_LENGTH", 10)
    assert diff_rendered("<p>one</p>", "<p>two</p>") is None


def test_past_the_work_limit_blocks_are_marked_whole(monkeypatch):
    monkeypatch.setattr(render_diff, "_MAX_WORK", 0)
    html = _diff("one two three\n\nsame\n", "one two four\n\nsame\n").html
    assert '<p data-diff="ins">one two four</p>' in html


def test_scattered_matches_stay_within_the_work_limit(monkeypatch):
    # The matcher walks the rest again for each match, so what counts is what it walked.
    walked = 0
    find = SequenceMatcher.find_longest_match

    def counting(self, alo=0, ahi=None, blo=0, bhi=None):
        nonlocal walked
        walked += (len(self.a) if ahi is None else ahi) - alo
        return find(self, alo, ahi, blo, bhi)

    monkeypatch.setattr(SequenceMatcher, "find_longest_match", counting)
    monkeypatch.setattr(render_diff, "_MAX_WORK", 100_000)
    old, new = (" ".join(f"{v}{n} same{n}" for n in range(1500)) for v in "ab")
    _diff(f"{old}\n", f"{new}\n")
    assert 0 < walked <= 100_000


@pytest.mark.parametrize("fence", ["```", "```py"])
def test_a_changed_line_of_code_marks_only_its_words(fence):
    html = _diff(f"{fence}\na = 1\nb = 2\nc = 3\n```\n", f"{fence}\na = 1\nb = 2\nc = 4\n```\n").html
    assert 'c = <del data-diff="del">3</del><ins data-diff="ins">4</ins>' in html


def test_a_repetitive_block_still_marks_only_its_change():
    # 240 symbols of two kinds: `difflib` ignores such common ones from 200 up.
    rows = ["0 1 0 0 1 0"] * 40
    html = _diff(
        "\n".join(["```", *rows, "```", ""]), "\n".join(["```", rows[0], "0 1 0 9 1 0", *rows[2:], "```", ""])
    ).html
    assert _marks(html, "del") == ["0"] and _marks(html, "ins") == ["9"]


def test_an_edited_block_counts_for_the_share_that_changed():
    text = " ".join(f"word{n}" for n in range(60))
    assert _diff(f"{text} smal\n", f"{text} small\n").changed < 0.05
    assert _diff("one two\n", "three four\n").changed == 1


# -- the screen ------------------------------------------------------------------


@pytest.fixture
def edited(client):
    client.put("/pages/hello.md", json={"content": "# Title\n\nA smal page.\n"})
    client.put("/pages/hello.md", json={"content": "# Title\n\nA small page.\n"}, headers={"If-Match": "*"})
    client.put("/pages/hello.md", json={"content": "# Title\n\nA small page.\n\nMore.\n"}, headers={"If-Match": "*"})
    return client


def test_the_diff_screen_is_the_page_with_its_changes(edited):
    html = edited.get("/wiki/hello?action=diff&rev=1.0&rev2=1.1").text
    assert 'A <del data-diff="del">smal</del><ins data-diff="ins">small</ins> page.' in html
    assert "Changes from v1.0 to v1.1." in html
    assert '<a href="/wiki/hello/history?a=1.0&amp;b=1.1#diff">source diff</a>' in html
    assert "More." not in html


def test_without_a_second_version_the_diff_is_with_the_live_page(edited):
    html = edited.get("/wiki/hello?action=diff&rev=1.1").text
    assert "Changes from v1.1 to v1.2." in html and '<p data-diff="ins">More.</p>' in html


def test_the_source_diff_links_to_the_page_one(edited):
    history = edited.get("/wiki/hello/history?a=1.0&b=1.2").text
    assert '<a href="/wiki/hello?action=diff&amp;rev=1.0&amp;rev2=1.2">show in the page</a>' in history


def test_the_notice_says_when_the_source_diff_is_better(edited):
    assert "is marked in the page" in edited.get("/wiki/hello?action=diff&rev=1.0&rev2=1.1").text
    assert "No words changed in the page's text" in edited.get("/wiki/hello?action=diff&rev=1.1&rev2=1.1").text
    edited.put("/pages/hello.md", json={"content": "Another text altogether.\n"}, headers={"If-Match": "*"})
    assert "Most of the page changed" in edited.get("/wiki/hello?action=diff&rev=1.0").text


@pytest.mark.parametrize("query", ["rev=9.9", "rev=1.0&rev2=9.9"])
def test_a_diff_with_a_missing_version_is_an_error_page(edited, query):
    resp = edited.get(f"/wiki/hello?action=diff&{query}")
    assert resp.status_code == 404
    assert "9.9" in resp.text and '<div class="shell-layout' in resp.text


def test_a_diff_of_a_deleted_page_still_works(edited):
    edited.delete("/pages/hello.md", headers={"If-Match": "*"})
    assert ">small</ins>" in edited.get("/wiki/hello?action=diff&rev=1.0&rev2=1.1").text
