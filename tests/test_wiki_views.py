"""HTTP-level tests for the new wiki-completion surface: /recent-changes,
/pages/{path}/backlinks, PageRead.links, and the server-rendered /wiki, /tags,
/assets views (docs/SPEC.md)."""

import json
import os
import re
import shutil
import subprocess
import unicodedata
from html import unescape
from pathlib import Path
from urllib.parse import quote, unquote

import pytest

from moziwiki import markup, templating
from moziwiki.markup import page_url
from moziwiki.storage.exceptions import PageNotFoundError, StorageAccessError, StorageMisconfiguredError
from moziwiki.storage.local import LocalFileStorage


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


@pytest.mark.parametrize("bad_limit", [0, -1, -100])
def test_recent_changes_limit_zero_or_negative_is_422(client, bad_limit):
    # Regression test for a round-4 audit finding: unlike the sibling
    # /pages/{path}/history endpoint (see test_pages.py's
    # test_history_limit_zero_or_negative_is_422), this `limit` had no
    # `ge=1` validation, so it passed straight through to
    # get_recent_changes()'s plain Python `changes[:limit]` slice --
    # limit=0 silently means "empty list" and a negative limit silently
    # means "all but the last |limit| entries" (`[:-1]` drops the oldest),
    # neither of which a caller could sensibly mean.
    for name in ("a", "b", "c"):
        client.put(f"/pages/{name}.md", json={"content": name})
    resp = client.get("/recent-changes", params={"limit": bad_limit})
    assert resp.status_code == 422


def test_recent_changes_limit_openapi_schema_does_not_falsely_declare_null_reachable(client):
    # Regression test for a confirmed LOW round-44 audit finding:
    # `limit: Annotated[int | None, Query(ge=1)] = 50` made the generated
    # OpenAPI schema declare `limit` as `anyOf: [{type: integer, minimum:
    # 1}, {type: null}]` -- but `None` is NEVER actually reachable at
    # runtime here (the default is `50`, not `None`; omitting the param
    # uses that default, and explicitly sending an empty/null value is
    # REJECTED with a 422 by `Query(ge=1)`, unlike the sibling
    # `/pages/{path}/history` endpoint where `limit=None`, reached via
    # omission, is a real, meaningful "unlimited" value) -- a codegen
    # consumer following the spec could reasonably construct a
    # `limit=null` request expecting success and get an unexpected 422.
    schema = client.app.openapi()
    limit_param = next(p for p in schema["paths"]["/recent-changes"]["get"]["parameters"] if p["name"] == "limit")
    assert limit_param["schema"] == {"type": "integer", "minimum": 1, "default": 50, "title": "Limit"}

    # And the runtime behavior the schema now accurately reflects: an
    # explicit null/empty value is a 422, not a successful "unlimited" request.
    resp = client.get("/recent-changes?limit=")
    assert resp.status_code == 422


def test_graph_endpoint(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    client.put("/pages/world.md", json={"content": "See [[hello]] and [[missing]].\n"})

    resp = client.get("/graph")
    assert resp.status_code == 200
    body = resp.json()
    assert sorted(body["nodes"]) == ["hello.md", "world.md"]
    assert body["unresolved"] == ["missing.md"]  # ".md"-normalized, see test_link_graph.py
    assert {"source": "world.md", "target": "hello.md"} in body["edges"]
    assert {"source": "world.md", "target": "missing.md"} in body["edges"]


def test_graph_endpoint_includes_page_tags(client):
    client.put("/pages/hello.md", json={"content": "---\ntags: [greeting]\n---\n#demo hi\n"})
    client.put("/pages/world.md", json={"content": "no tags\n"})

    resp = client.get("/graph")
    body = resp.json()
    assert body["page_tags"] == {"hello.md": ["demo", "greeting"]}


# -- HTML views ---------------------------------------------------------------


def test_the_site_root_leads_to_the_page_list(client):
    """Round 56. `GET /` had no route at all, so the first address anyone
    types answered FastAPI's default 22 bytes of `{"detail":"Not Found"}` --
    while `/wiki/DoesNotExist.md` beside it got this app's full styled HTML
    error page.

    Asserted through the redirect, on the reader's terms: whoever opens the
    site root ends up looking at the page list itself, not at something
    that merely resembles it.
    """
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert resp.text == client.get("/wiki").text


def test_the_site_root_redirects_rather_than_rendering_a_second_page_list(client):
    """A redirect, and a TEMPORARY one.

    Not a second render at `/`: `base.html`'s wordmark goes to `/wiki`, which
    decides what the wiki opens with, and the two could differ.

    301/308 are excluded deliberately, not incidentally. A permanent
    redirect is cached indefinitely, so where a wiki opens could not change
    again for a client that ever visited.
    """
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code in {302, 303, 307}, resp.status_code
    followed = client.get(resp.headers["location"])
    assert followed.status_code == 200
    assert followed.text == client.get("/wiki").text


def test_wiki_list_view(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/wiki")
    assert resp.status_code == 200
    # Scoped to the page-list body, not the whole response: every screen
    # now has a sidebar (see _page_list_html's docstring below) that also
    # lists "hello.md", so an unscoped "in resp.text" check would still
    # pass even if list_pages_view's own <ul class="page-list"> rendering
    # were completely broken.
    assert ">hello<" in _page_list_html(resp.text)


def test_wiki_list_view_new_page_button_links_to_an_unused_path(client):
    resp = client.get("/wiki")
    assert 'href="/wiki/untitled/edit"' in resp.text


def test_wiki_list_view_new_page_button_avoids_a_real_untitled_page(client):
    # Regression test for a confirmed round-8 audit finding: the "New
    # page" button used to link to a hardcoded "/wiki/untitled.md/edit"
    # unconditionally -- if a page genuinely existed at that exact path,
    # clicking it silently opened that page's real content for editing
    # instead of a blank editor.
    client.put("/pages/untitled.md", json={"content": "Someone's real page, not a placeholder.\n"})
    resp = client.get("/wiki")
    assert 'href="/wiki/untitled-2/edit"' in resp.text
    assert 'href="/wiki/untitled/edit"' not in resp.text


def test_wiki_list_view_new_page_button_skips_multiple_taken_names(client):
    client.put("/pages/untitled.md", json={"content": "taken\n"})
    client.put("/pages/untitled-2.md", json={"content": "also taken\n"})
    resp = client.get("/wiki")
    assert 'href="/wiki/untitled-3/edit"' in resp.text


def test_the_wiki_opens_with_its_front_page(client):
    def opens():
        answer = client.get("/wiki", follow_redirects=False)
        return answer.status_code, answer.headers["location"]

    client.put("/pages/notes/Home.md", json={"content": "a folder's own\n"})
    assert opens() == (307, "/all-pages")
    client.put("/pages/FrontPage.md", json={"content": "x\n"})
    assert opens() == (307, "/wiki/FrontPage")
    client.put("/pages/Home.md", json={"content": "x\n"})
    assert opens() == (307, "/wiki/Home")
    assert "All pages (3)" in client.get("/all-pages").text


def test_a_new_page_asks_for_its_name(client):
    def field(url):
        found = re.search(r'<input id="wiki-name"[^>]*>', client.get(url).text)
        return found and found[0]

    client.put("/pages/hello.md", json={"content": "hi\n"})
    assert 'value=""' in field("/wiki/untitled/edit")
    assert 'value="notes/Asked for"' in field("/wiki/notes/Asked%20for/edit")  # from a red link
    assert field("/wiki/hello/edit") is None
    client.delete("/pages/hello.md")
    assert field("/wiki/hello/edit?version=1.0") is None  # brings back that page, under its name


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


# -- InvalidPagePathError must render as HTML here, not leak the app-wide
# JSON handler's raw application/json into the wiki UI shell (found
# auditing this -- "notes/readme.txt" doesn't end in .md, so storage
# rejects it with InvalidPagePathError, same as it would for control
# characters/traversal/etc; this is just the one HTTP actually lets through
# unmangled, see test_local_storage.py's module docstring on why).


def test_wiki_page_view_invalid_path_is_html_not_json(client):
    resp = client.get("/wiki/notes/.readme")
    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


def test_wiki_edit_view_invalid_path_is_html_not_json(client):
    resp = client.get("/wiki/notes/.readme/edit")
    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/html")


# -- PageEncodingError (a page's .md file isn't valid UTF-8) must also
# render as HTML here, not leak the app-wide JSON handler -- same
# "InvalidPagePathError above" reasoning, different exception. Regression
# tests for a round-4 audit finding: read_page() didn't used to catch
# UnicodeDecodeError at all, so these all 500'd instead of degrading
# cleanly (tag_view especially -- it scans every page, so one bad file used
# to break the whole tag index, not just the page it belongs to).


def test_wiki_page_view_non_utf8_page_is_html_422(client, tmp_path):
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8")

    resp = client.get("/wiki/bad.md")
    assert resp.status_code == 422
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


def test_wiki_page_view_of_a_directly_placed_page_shows_explicit_empty_history_text(client, tmp_path):
    # Regression test for a confirmed LOW round-43 audit finding: a page
    # whose .md file was placed directly on disk, bypassing write_page()
    # entirely (storage/local.py's own module docstring treats this as a
    # first-class, documented scenario, not a contrived one) has
    # version=author=date="" (SimpleRCS's own "live file present, no
    # history yet" shape) -- _meta_text()/version_badge() used to render
    # this as a bare, confusing `<span class="meta"> · </span>` and
    # `<span class="version-badge">v</span>` (a lone middle-dot and a
    # stray "v" with nothing after it) instead of explaining what's
    # actually going on.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "direct.md").write_text("directly placed content\n")

    resp = client.get("/wiki/direct.md")
    assert resp.status_code == 200
    assert "no history recorded yet" in resp.text
    assert "unversioned" in resp.text
    assert '<span class="meta"> ·' not in resp.text
    assert 'class="version-badge">v<' not in resp.text


def test_list_pages_view_of_a_directly_placed_page_shows_explicit_empty_history_text(client, tmp_path):
    # Companion to the test above: the SAME empty-metadata state must
    # also render clearly on the wiki-wide page-list screen, not just the
    # page's own header.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "direct.md").write_text("directly placed content\n")

    resp = client.get("/wiki")
    assert resp.status_code == 200
    assert "no history recorded yet" in resp.text
    assert "unversioned" in resp.text


def test_wiki_edit_view_non_utf8_page_is_html_422(client, tmp_path):
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8")

    resp = client.get("/wiki/bad.md/edit")
    assert resp.status_code == 422
    assert resp.headers["content-type"].startswith("text/html")


def test_tag_index_view_skips_a_non_utf8_page_instead_of_crashing(client, tmp_path):
    client.put("/pages/hello.md", json={"content": "#greeting hi\n"})
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk #greeting")

    resp = client.get("/tags/greeting")

    assert resp.status_code == 200  # not 500 -- whole-wiki tag index survives one bad file
    list_html = _page_list_html(resp.text)
    assert ">hello<" in list_html
    assert ">bad<" not in list_html


def test_wiki_history_view_invalid_path_is_html_not_json(client):
    resp = client.get("/wiki/notes/.readme/history")
    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/html")


def test_wiki_version_view_invalid_path_is_html_not_json(client):
    resp = client.get("/wiki/notes/.readme/versions/1.0")
    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/html")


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


def test_katex_auto_render_is_scoped_to_page_content_not_the_whole_document(client):
    # Regression test for a confirmed major round-28 audit finding: KaTeX's
    # auto-render extension was wired up with `onload="renderMathInElement
    # (document.body);"` -- no element scope -- so ONCE loaded on a page
    # that legitimately contains math, it walked the ENTIRE document.body,
    # not just the <article> that actually contains the math. This app has
    # no auth and page-path validation places essentially no character
    # restriction on segments -- $, \, (, ), [, ] (KaTeX's default
    # delimiters) are all legal in a page path -- so any anonymous client
    # could create a page literally named e.g. "$$oops$$.md", and that
    # literal (HTML-escaped but NOT KaTeX-delimiter-escaped) text sitting
    # in the sidebar nav of EVERY other math-containing page would get
    # misinterpreted by KaTeX as a LaTeX formula, visually corrupting that
    # page's nav entry for every visitor. Fixed by scoping
    # renderMathInElement() to #page-content (the <article> wrapping this
    # page's own rendered markdown) instead of document.body.
    client.put("/pages/$$oops$$.md", json={"content": "not math, just an unfortunate page name\n"})
    client.put("/pages/docs/math.md", json={"content": "Some text with math $x^2$ here.\n"})

    resp = client.get("/wiki/docs/math.md")
    assert resp.status_code == 200
    # The unfortunate page name is indeed present in the sidebar, literal
    # and unescaped for KaTeX's own delimiter syntax -- confirming this
    # test actually exercises the hazard, not a scenario that can't occur.
    assert ">$$oops$$</a>" in resp.text
    # The fix itself: renderMathInElement must be scoped to #page-content,
    # never called against the unscoped document.body.
    assert "renderMathInElement(document.body)" not in resp.text
    assert "document.getElementById('page-content')" in resp.text
    assert '<article id="page-content">' in resp.text


def test_wiki_page_view_renders_block_reference_id_and_link(client):
    client.put("/pages/target.md", json={"content": "Important note. ^myblock\n"})
    client.put("/pages/source.md", json={"content": "See [[target#^myblock]].\n"})

    target_resp = client.get("/wiki/target.md")
    source_resp = client.get("/wiki/source.md")

    assert 'id="myblock"' in target_resp.text
    assert 'href="/wiki/target#myblock"' in source_resp.text


def test_wiki_edit_view_prefills_existing_content(client):
    client.put("/pages/hello.md", json={"content": "existing content\n"})
    resp = client.get("/wiki/hello.md/edit")
    assert resp.status_code == 200
    assert "existing content" in resp.text


def test_wiki_edit_view_works_for_new_page(client):
    resp = client.get("/wiki/brand-new.md/edit")
    assert resp.status_code == 200


def _textarea_source_text(html: str) -> str:
    # Everything between the opening `<textarea ...>` tag and `</textarea>`,
    # exactly as served -- i.e. what a real browser's HTML parser would
    # feed to its own leading-LF-stripping rule before exposing `.value`.
    #
    # Found by the opening tag and the END of it, not by a literal copy of
    # the whole tag: this used to spell out `<textarea id="wiki-editor"
    # class="wiki-editor">` in full, so adding `spellcheck`/`aria-*` to the
    # control -- which cannot affect the leading-newline rule this test is
    # about -- raised `ValueError: substring not found` here instead of
    # failing on the property. The id is what identifies the control; the
    # rest of the tag is not this test's business.
    open_tag = html.index('<textarea id="wiki-editor"')
    start = html.index(">", open_tag) + 1
    end = html.index("</textarea>", start)
    return html[start:end]


def test_wiki_edit_view_preserves_a_leading_blank_line_in_page_content(client):
    # Regression test for a confirmed MEDIUM round-44 audit finding: per
    # the HTML spec, a LINE FEED that is the very first character of a
    # <textarea>'s content is silently discarded by the browser's parser
    # and never reaches `.value` -- confirmed live via Playwright before
    # this fix: a page saved with content `"\n\nSecond line after
    # blank\n"` (i.e. starting with a real blank line) read back through
    # `document.getElementById('wiki-editor').value` as
    # `"\nSecond line after blank\n"`, one blank line already silently
    # gone before the user typed anything. Hitting Save at that point --
    # the common case for someone opening the editor just to fix
    # something further down the page -- would silently write the
    # corrupted, one-line-shorter content back over the real page.
    #
    # The fix is a single deliberate `\n` inserted right after the
    # opening `<textarea>` tag, before the page's own (escaped) content:
    # the browser's stripping rule consumes THAT newline instead (it's
    # now the first character), so the page's own content -- including
    # its own leading blank line(s) -- survives into `.value` untouched.
    # This asserts the raw served HTML carries exactly that shape: one
    # deliberate leading `\n`, followed by the real content unchanged.
    content = "\n\nSecond line after blank\n"
    client.put("/pages/leading-blank.md", json={"content": content})

    resp = client.get("/wiki/leading-blank.md/edit")

    assert _textarea_source_text(resp.text) == "\n" + content


def test_wiki_edit_view_does_not_add_a_spurious_leading_blank_line_for_ordinary_content(client):
    # Companion to the fix above: the one deliberate padding `\n` must be
    # consumed entirely by the browser's own stripping rule for ordinary
    # content that does NOT start with a blank line -- i.e. `.value` must
    # come back as exactly the original content, with no visible extra
    # blank line at the top of the editor. The raw served HTML still
    # carries the padding `\n` (that's the point -- it's stripped by the
    # browser, not by this server), so this asserts the source shape
    # directly: exactly one leading `\n` (the padding), then the real
    # content verbatim.
    content = "First line\nSecond line\n"
    client.put("/pages/no-leading-blank.md", json={"content": content})

    resp = client.get("/wiki/no-leading-blank.md/edit")

    assert _textarea_source_text(resp.text) == "\n" + content


def test_wiki_edit_view_embeds_the_pages_current_version_for_if_match(client):
    # Regression test for a confirmed major round-31 audit finding: the
    # edit view never captured or sent the page's version at all --
    # saveWikiPage()'s fetch() PUT carried no If-Match header, so
    # storage.write_page() performed an unconditional overwrite
    # regardless of concurrent edits, silently defeating this API's own
    # carefully-built RFC 7232 conditional-write protection for the one
    # editing surface most real users actually use. WIKI_PAGE_VERSION is
    # now embedded and sent back as If-Match.
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.get("/wiki/hello.md/edit")
    assert 'const WIKI_PAGE_VERSION = "1.0";' in resp.text
    assert "headers['If-Match'] = JSON.stringify(WIKI_PAGE_VERSION);" in resp.text


def test_wiki_edit_view_of_a_new_page_embeds_null_version_for_if_none_match(client):
    # Regression guard for the fix above: a page that doesn't exist yet
    # has no version to echo back as If-Match -- WIKI_PAGE_VERSION must be
    # `null` (not "", not omitted), and saveWikiPage() must send
    # If-None-Match: "*" (create-only) instead, so a page someone else
    # creates at this exact path before Save still can't be silently
    # overwritten either.
    resp = client.get("/wiki/brand-new.md/edit")
    assert "const WIKI_PAGE_VERSION = null;" in resp.text
    assert "headers['If-None-Match'] = '*';" in resp.text


# -- reverting: /wiki/{path}/edit?version= (round 56) ---------------------------
#
# SimpleRCS is this project's only version control (principle 1) and every
# screen here is built around per-page history -- and nothing in any surface
# could put an old version back. `revert`/`restore`/`rollback` appeared in
# zero routes, zero templates and zero MCP tools; version.html rendered the
# old text in a `<pre>` with two links and no way to act on it, so recovering
# from a bad `(external edit)` capture (docs/SPEC.md:125 measured that one
# writes a version of something that never happened, permanently, into
# history) meant selecting text out of a browser by hand.
#
# The design these guards pin: a LINK to the ordinary editor, prefilled from
# the old version. No new screen, no new write path, no new storage method,
# no JavaScript. The save is the same conditional PUT every other caller
# makes, carrying the LIVE page's ETag, and it APPENDS -- history is never
# rewritten.


def _page_version_const(html: str) -> str | None:
    """The value the edit screen hands the browser as `WIKI_PAGE_VERSION`,
    which edit_save.js sends back as `If-Match` -- `None` for a page that
    doesn't exist yet.

    Read out of the served HTML rather than matched as a whole line, and
    read at all rather than searched for as a substring: on a revert screen
    the OLD version string also appears in the banner's link and in the
    prefilled edit summary, so `'"1.0"' not in html` would pass for the
    wrong reason (or fail for one). This asks the one question that
    decides whether the save 412s."""
    marker = "const WIKI_PAGE_VERSION = "
    start = html.index(marker) + len(marker)
    return json.loads(html[start : html.index(";", start)])


def _editor_links_on(html: str, path: str) -> list[str]:
    # Every href on a rendered screen that leads into this page's editor.
    # Scraped, not matched against a copy of the template's own markup: the
    # property these tests are about is "from here you can REACH an editor
    # holding that version", which survives the link being reworded, moved,
    # or given a different position on the page.
    return [href for href in re.findall(r'href="([^"]+)"', html) if href.startswith(f"{page_url(path)}/edit")]


def test_the_version_screen_offers_a_way_back_to_that_version(client):
    client.put("/pages/hello.md", json={"content": "original\n"})
    client.put("/pages/hello.md", json={"content": "replaced\n"}, headers={"If-Match": '"1.0"'})

    version_screen = client.get("/wiki/hello.md/versions/1.0")
    assert version_screen.status_code == 200

    links = _editor_links_on(version_screen.text, "hello.md")
    assert links, (
        "the version screen offers no route into an editor -- reading an old version "
        "with no way to act on it is the defect round 56 closed"
    )
    # Following each one has to land on that version's BYTES, not merely on
    # an editor: a link to the plain `/edit` screen would satisfy "a link
    # exists" while loading the live content and reverting nothing.
    for link in links:
        editor = client.get(link)
        assert editor.status_code == 200
        assert _textarea_source_text(editor.text) == "\noriginal\n"


def test_editing_from_an_old_version_still_writes_against_the_live_page(client):
    # The trap this pins, measured before the fix was written: echoing the
    # HISTORICAL version back as the editor's `WIKI_PAGE_VERSION` reads like
    # the obvious thing to do and 412s on every version that is not HEAD --
    # i.e. on every version anyone would ever open this editor from.
    # `pages.py`'s _VERSION_ETAG_RESPONSE_HEADER states the same rule for the
    # JSON API. Only `content` comes from the old version.
    client.put("/pages/hello.md", json={"content": "original\n"})
    client.put("/pages/hello.md", json={"content": "replaced\n"}, headers={"If-Match": '"1.0"'})

    editor = client.get("/wiki/hello.md/edit", params={"version": "1.0"})

    assert editor.status_code == 200
    assert _textarea_source_text(editor.text) == "\noriginal\n"
    assert _page_version_const(editor.text) == "1.1"
    # And it actually gets through: the same conditional write edit_save.js
    # would make, made here with the value this response just handed it.
    # Asserting the const alone would still pass if the header format drifted.
    saved = client.put(
        "/pages/hello.md",
        json={"content": "original\n"},
        headers={"If-Match": json.dumps(_page_version_const(editor.text))},
    )
    assert saved.status_code == 200


def test_putting_an_old_version_back_appends_a_version_and_rewrites_nothing(client):
    client.put("/pages/hello.md", json={"content": "original\n"})
    client.put("/pages/hello.md", json={"content": "replaced\n"}, headers={"If-Match": '"1.0"'})

    def history_contents() -> set[tuple[str, str]]:
        versions = [entry["version"] for entry in client.get("/pages/hello.md/history").json()]
        return {(v, client.get(f"/pages/hello.md/versions/{v}").json()["content"]) for v in versions}

    before = history_contents()

    editor = client.get("/wiki/hello.md/edit", params={"version": "1.0"})
    restored = client.put(
        "/pages/hello.md",
        # `[1:]` drops the template's deliberate padding newline, which is
        # what a browser's own textarea-parsing rule drops before `.value`
        # (see _textarea_source_text). This is the byte sequence a real
        # author would submit.
        json={"content": _textarea_source_text(editor.text)[1:], "message": "Revert to v1.0"},
        headers={"If-Match": json.dumps(_page_version_const(editor.text))},
    )
    assert restored.status_code == 200

    # A PROPER SUPERSET, asserted as one: every (version, content) pair that
    # existed before is still there byte-for-byte, and something was added.
    # This is the principle-1 property -- a revert that rewrote or dropped
    # history would break the subset relation, and a revert that quietly did
    # nothing would break the strictness. Neither is a count.
    after = history_contents()
    assert before < after
    assert client.get("/pages/hello.md").json()["content"] == "original\n"


def test_editing_from_a_version_of_a_deleted_page_creates_rather_than_overwrites(client):
    # storage/local.py:211 leaves the door open for "a future restore
    # endpoint that just re-commits an old checkout()". This fills that slot
    # with no endpoint and, deliberately, with no special case in the view
    # either: the live read 404s, so `version` is already None and the editor
    # already sends `If-None-Match: "*"` (create-only). A page someone else
    # recreates at this path between load and Save still cannot be silently
    # overwritten -- the restore is subject to the same protection as any
    # other create.
    client.put("/pages/gone.md", json={"content": "original\n"})
    client.put("/pages/gone.md", json={"content": "replaced\n"}, headers={"If-Match": '"1.0"'})
    assert client.delete("/pages/gone.md", headers={"If-Match": '"1.1"'}).status_code == 204

    editor = client.get("/wiki/gone.md/edit", params={"version": "1.0"})

    assert editor.status_code == 200
    assert _textarea_source_text(editor.text) == "\noriginal\n"
    assert _page_version_const(editor.text) is None
    assert "headers['If-None-Match'] = '*';" in editor.text

    restored = client.put(
        "/pages/gone.md",
        json={"content": "original\n", "message": "Revert to v1.0"},
        headers={"If-None-Match": "*"},
    )
    assert restored.status_code == 201
    # The tombstone commit is still in the history, and the restore sits
    # after it -- the soft delete was not undone, it was written past.
    versions = [entry["version"] for entry in client.get("/pages/gone.md/history").json()]
    assert {"1.0", "1.1", "1.2"} < set(versions)


def test_editing_from_the_version_the_page_is_already_at_does_not_claim_a_revert(client):
    # `?version=` naming HEAD is not a revert -- the editor loads exactly
    # what it would have loaded anyway. Measured: without the
    # `from_version != version` half of the template's condition, this
    # screen announces "Editing from v1.0 ... saving writes a new version"
    # and prefills "Revert to v1.0" as the summary of a save that changes
    # nothing, which is a false statement written permanently into the
    # history the moment the author hits Save.
    client.put("/pages/hello.md", json={"content": "only ever version\n"})

    editor = client.get("/wiki/hello.md/edit", params={"version": "1.0"})

    assert editor.status_code == 200
    assert _textarea_source_text(editor.text) == "\nonly ever version\n"
    assert "Revert to v1.0" not in editor.text
    assert "Editing from" not in editor.text


def test_editing_from_a_version_preserves_a_leading_blank_line(client):
    # The round-44 padding newline has to hold for content arriving from
    # `get_version()` too, not only from `read_page()`: a revert whose source
    # started with a blank line would otherwise write back one line shorter
    # than the version it claims to restore -- silent corruption performed by
    # the recovery tool.
    content = "\n\nSecond line\n"
    client.put("/pages/blank-first.md", json={"content": content})
    client.put("/pages/blank-first.md", json={"content": "flattened\n"}, headers={"If-Match": '"1.0"'})

    editor = client.get("/wiki/blank-first.md/edit", params={"version": "1.0"})

    assert _textarea_source_text(editor.text) == "\n" + content


@pytest.mark.parametrize("bad_version", ["9.9", "", "..", "../../etc/passwd", "HEAD"])
def test_editing_from_a_version_that_is_not_there_is_an_html_404(client, bad_version):
    # `?version=` takes no `{version:version}` convertor (it is a query
    # parameter, and the sibling route's convertor cannot see one). It needs
    # none: `get_version()` looks the string up in the PARSED history rather
    # than building a filesystem path from it, so every one of these -- path
    # traversal included -- is an ordinary VersionNotFoundError.
    client.put("/pages/hello.md", json={"content": "live content\n"})

    resp = client.get("/wiki/hello.md/edit", params={"version": bad_version})

    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text
    # Failing OPEN is the real hazard here, not the status code: an editor
    # that silently fell back to the live page would look like it had loaded
    # the requested version, and Saving would then "revert" the page to
    # exactly what it already said.
    assert "live content" not in resp.text


def test_editing_from_a_version_of_a_page_whose_live_file_is_unreadable_is_an_honest_error(client, tmp_path):
    # A recorded DEAD END, pinned rather than papered over (docs/SPEC.md
    # §5.3 lists it as a remaining gap): when the live `.md` is not valid
    # UTF-8, the version screen still works -- `get_version()` reads the
    # `.srcs` history and decodes it with `errors="replace"` -- so it offers
    # the link, and the editor refuses it, because `read_page()` raises
    # PageEncodingError before `?version=` is ever consulted. That is the
    # corruption for which reverting is most needed.
    #
    # 422 rather than an editor prefilled from history is nonetheless the
    # honest answer as things stand: this screen's Save writes with the LIVE
    # page's ETag, and there is no ETag for content nobody could decode.
    client.put("/pages/bad.md", json={"content": "recoverable text\n"})
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8")

    version_screen = client.get("/wiki/bad.md/versions/1.0")
    assert version_screen.status_code == 200
    assert _editor_links_on(version_screen.text, "bad.md"), "the offer is made"

    editor = client.get("/wiki/bad.md/edit", params={"version": "1.0"})

    assert editor.status_code == 422
    assert editor.headers["content-type"].startswith("text/html")
    # No editor at all -- not an empty one, and not one holding the history's
    # text under a Save that cannot succeed.
    assert "<textarea" not in editor.text


def test_wiki_edit_view_shows_a_conflict_message_on_412(client):
    # Regression guard for the fix above: a stale Save must surface a
    # clear, actionable message distinguishing "someone else changed this
    # page" from a generic/transient failure -- not just "Save failed:
    # 412", which would leave a user thinking a bare retry (silently
    # clobbering the other edit anyway) was the right fix.
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.get("/wiki/hello.md/edit")
    assert "resp.status === 412" in resp.text
    assert "changed by someone else since you started editing" in resp.text


def test_wiki_edit_view_save_handles_a_network_level_fetch_failure(client):
    # Regression test for a confirmed MEDIUM round-36 audit finding:
    # `fetch()` itself REJECTS (never resolves to a Response) on a
    # network-level failure -- a dropped connection, an ad blocker,
    # a corporate proxy, a transient DNS blip -- distinct from every
    # HTTP-status branch this function already handled (200/412/other).
    # Before this fix, that rejection propagated as an uncaught
    # TypeError with no alert() and no indication anything went wrong --
    # verified live end-to-end via Playwright (aborted the PUT at the
    # network layer via page.route(), clicked Save, confirmed an
    # alert() now fires instead of a silent uncaught exception).
    resp = client.get("/wiki/hello.md/edit")
    save_fn_body = resp.text.split("async function saveWikiPage()", 1)[1].split("\n}\n", 1)[0]
    assert "try {" in save_fn_body
    assert "} catch (e) {" in save_fn_body
    assert "alert('Save failed: ' + e.message" in save_fn_body


def test_format_date_trims_to_the_minute_and_hands_back_any_other_shape_whole(client):
    """The one filter every timestamp on every screen goes through, asserted.

    Regression test for a confirmed round-52 audit finding: `format_date()`
    was the only function in `moziwiki/` with 100% mutation survival. All six
    of its mutants lived through the whole suite -- `>= 16` to `>` and to
    `<=`, `== "T"` to `!=`, `and` to `or`, and BOTH `return`s replaced by
    `return None`. The last pair is the load-bearing one: the function could
    answer `None` to every input, every history row and every version header
    could render the literal string "None", and nothing failed. It is
    registered as a Jinja filter and reaches the screen through
    `_macros.html`'s `meta_text`, so that is four screens (the page header,
    `history`, `list_pages`, `recent_changes`) with no assertion behind them.

    One case per mutant, and then the same value through a real response,
    because a unit test on a filter cannot see it being unregistered.
    """
    from moziwiki.templating import format_date

    # The shape SimpleRCS's engine records, and the whole point of the filter:
    # microseconds are noise, so 26 characters become 16.
    assert format_date("2026-08-04T18:10:20.442418") == "2026-08-04 18:10"
    # `>= 16`, not `> 16`: a timestamp recorded to the minute is already
    # exactly the length this trims to.
    assert format_date("2026-08-04T18:10") == "2026-08-04 18:10"
    # `>= 16`, not `<= 16`: one character short is a shape this does not own.
    assert format_date("2026-08-04T18:1") == "2026-08-04T18:1"
    # `== "T"`, not `!=`: same length, same fields, no ISO separator.
    assert format_date("2026-08-04 18:10:20") == "2026-08-04 18:10:20"
    # `and`, not `or`: with `or` this raises IndexError rather than falling
    # back, which is the docstring's promise inverted into a 500.
    assert format_date("nope") == "nope"
    assert format_date("") == ""

    client.put("/pages/hello.md", json={"content": "v1\n"})
    recorded = client.get("/pages/hello.md/history").json()[0]["date"]
    assert "T" in recorded and len(recorded) >= 16, recorded
    shown = client.get("/wiki/hello.md/history")
    assert shown.status_code == 200
    assert format_date(recorded) in shown.text, recorded
    # And the raw one is not also on the page: a filter that stopped being
    # applied would leave both readings true if this only looked for the
    # trimmed one.
    assert recorded not in shown.text
    assert re.search(r"·\s*\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?![\d.])", shown.text), (
        "no minute-precision timestamp on the history screen at all"
    )


def test_wiki_history_view_and_diff(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    client.put("/pages/hello.md", json={"content": "v1\nv2\n"}, headers={"If-Match": "*"})
    resp = client.get("/wiki/hello.md/history", params={"a": "1.0", "b": "1.1"})
    assert resp.status_code == 200
    assert "v2" in resp.text


def test_wiki_history_view_colors_a_removed_first_hunk_line_using_real_diff_output(client):
    # Regression test for a confirmed HIGH round-34 audit finding: the
    # raw diff text from storage.diff_versions() used to glue each hunk's
    # "@@ ... @@" header directly onto its own first body line with no
    # separating newline (a real simple_rcs quirk, fixed at the storage
    # layer in _fix_missing_hunk_header_newline()) -- _render_diff_lines()
    # then merged the header and that first line into ONE uncolored gray
    # span, so a REMOVED first line displayed with zero diff-del red
    # styling. Uses REAL diff_versions() output through the actual HTTP
    # view (not a hand-constructed well-formed diff string, which
    # test_diff_view_colors_a_removed_line_starting_with_minusminus below
    # uses and which never exercised this bug).
    client.put("/pages/hello.md", json={"content": "# Hello\n\nbody\n"})
    client.put("/pages/hello.md", json={"content": "# Hello v2\n\nbody\n"}, headers={"If-Match": "*"})

    resp = client.get("/wiki/hello.md/history", params={"a": "1.0", "b": "1.1"})
    assert resp.status_code == 200
    # The removed heading line must be its own, separately-colored red
    # (diff-del) span -- not merged into the gray diff-hunk span.
    assert '<span class="diff-hunk">@@ -1,3 +1,3 @@</span>' in resp.text
    assert '<span class="diff-del">-# Hello</span>' in resp.text


def test_wiki_version_view(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    client.put("/pages/hello.md", json={"content": "v2\n"})
    resp = client.get("/wiki/hello.md/versions/1.0")
    assert resp.status_code == 200
    assert "v1" in resp.text


def test_wiki_version_view_preserves_a_leading_blank_line_in_page_content(client):
    # Regression test for a confirmed LOW round-44 audit finding: the same
    # root cause and fix as the edit view's own identical bug (see
    # test_wiki_edit_view_preserves_a_leading_blank_line_in_page_content
    # above) -- a LINE FEED that is the very first character of a `<pre>`
    # element's content is, per the HTML spec, silently discarded by the
    # browser's parser, exactly as it is for `<textarea>`. Confirmed live
    # via Playwright before this fix: a historical version whose content
    # was `"\n\nSecond line\n"` rendered with
    # `document.querySelector('pre').textContent` reading back as
    # `"\nSecond line\n"` -- one blank line silently missing from the
    # DISPLAYED content of a version this route claims to show verbatim.
    # Lower severity than the editor's own version of this bug (nothing
    # gets written back -- this route is read-only), but still a wrong,
    # silently-lossy rendering. The fix is the same deliberate leading
    # `\n` right after the opening `<pre>` tag, consumed by the browser's
    # own stripping rule instead of the page's real content.
    content = "\n\nSecond line\n"
    client.put("/pages/version-leading-blank.md", json={"content": content})

    resp = client.get("/wiki/version-leading-blank?action=raw&rev=1.0")

    # `</p>\n<pre>`, not a bare `<pre>`. The reason was the inline <style>
    # block, whose CSS carried a literal `<pre>` inside a comment
    # (documentation text, not a tag) that a bare search matched first;
    # round 56 linked that stylesheet instead of inlining it, so the false
    # match is gone. The anchor stays: it names the real template shape --
    # this page's content immediately after the version's meta-info <p> --
    # which is what the assertion below is actually about, and it costs
    # nothing to keep pinning it.
    start = resp.text.index("</p>\n<pre>") + len("</p>\n<pre>")
    end = resp.text.index("</pre>", start)
    assert resp.text[start:end] == "\n" + content


def test_wiki_version_view_does_not_add_a_spurious_leading_blank_line_for_ordinary_content(client):
    # Companion to the fix above: for content that does NOT start with a
    # blank line, the one deliberate padding `\n` must be fully consumed
    # by the browser's own stripping rule, so nothing extra is visible in
    # the rendered <pre>. The raw served HTML still carries the padding
    # `\n` (it's stripped by the browser, not by this server) -- asserted
    # directly here as exactly one leading `\n`, then the real content.
    content = "First line\nSecond line\n"
    client.put("/pages/version-no-leading-blank.md", json={"content": content})

    resp = client.get("/wiki/version-no-leading-blank?action=raw&rev=1.0")

    # See the sibling test above for why this anchors on `</p>\n<pre>`
    # rather than a bare `<pre>`.
    start = resp.text.index("</p>\n<pre>") + len("</p>\n<pre>")
    end = resp.text.index("</pre>", start)
    assert resp.text[start:end] == "\n" + content


def test_wiki_malformed_version_gets_a_clear_error_not_a_confusing_md_suffix_message(client):
    # Regression test for a confirmed MEDIUM round-36 audit finding: the
    # identical malformed-version confusion the JSON API had (see
    # test_malformed_version_gets_a_clear_error_not_a_confusing_md_suffix_message
    # in test_pages.py) reproduces on this HTML view's own
    # /wiki/{path:path}/versions/{version:version} route, since it falls
    # through to the same bare /wiki/{path:path} route on a non-match.
    client.put("/pages/foo.md", json={"content": "v1\n"})
    resp = client.get("/wiki/foo.md/versions/1.2.3")
    assert resp.status_code == 400
    assert "not a valid version string" in resp.text


def _corrupt_history_file(tmp_path, path="a.md"):
    """Shared setup for the two StorageCorruptionError-in-an-HTML-view
    tests below: hand-corrupts an intermediate delta the same way
    tests/test_local_storage.py::test_get_version_of_corrupted_delta_raises_storage_corruption
    does, so storage.get_version()/diff_versions() raise StorageCorruptionError."""
    history_path = tmp_path / "wiki" / ".srcs" / f"{path}.srcs"
    content = history_path.read_text()
    corrupted = content.replace("delta @d3 1\n@;", "delta @d3 abc\n@;")
    assert corrupted != content, "corruption target string not found -- SimpleRCS's on-disk format changed"
    history_path.write_text(corrupted)


def test_wiki_version_view_of_corrupted_history_is_html_500(client, tmp_path):
    # Regression test for a confirmed round-8 audit finding: version_view()
    # didn't catch StorageCorruptionError, so a corrupted .srcs file leaked
    # a raw application/json 500 into this HTML-only view -- exactly the
    # failure mode this route's other except blocks (InvalidPagePathError,
    # PageNotFoundError) already exist to prevent, round 7's storage-layer
    # fix just wasn't threaded through to every HTML view calling into it.
    client.put("/pages/a.md", json={"content": "v1\n"})
    client.put("/pages/a.md", json={"content": "v1\nv2\n"}, headers={"If-Match": "*"})
    client.put("/pages/a.md", json={"content": "v1\nv2\nv3\n"}, headers={"If-Match": "*"})
    _corrupt_history_file(tmp_path)

    resp = client.get("/wiki/a.md/versions/1.0")

    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


def test_wiki_history_view_diff_of_corrupted_history_degrades_in_place(client, tmp_path):
    # Same finding as test_wiki_version_view_of_corrupted_history_is_html_500,
    # for history_view()'s diff sub-section (diff_versions()). Unlike
    # version_view, a full error_page here would be wrong -- the rest of
    # the history page (the delta spine) is still valid -- so this
    # degrades the same way VersionNotFoundError already does: an inline
    # message in place of the diff, not a 500.
    client.put("/pages/a.md", json={"content": "v1\n"})
    client.put("/pages/a.md", json={"content": "v1\nv2\n"}, headers={"If-Match": "*"})
    client.put("/pages/a.md", json={"content": "v1\nv2\nv3\n"}, headers={"If-Match": "*"})
    _corrupt_history_file(tmp_path)

    resp = client.get("/wiki/a.md/history", params={"a": "1.0", "b": "1.2"})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert "appears corrupted" in resp.text
    assert "History" in resp.text  # rest of the page still rendered


# -- error branches in history_view/version_view that were uncovered before
# the round-4 audit (found via `pytest --cov`): a never-created page's
# history/version pages, and an inline diff request naming an unknown
# version. All three must render the wiki UI shell (styled error_page), the
# same "no raw JSON leaking into an HTML view" contract the
# InvalidPagePathError tests above already pin for the *400* case -- these
# pin it for the *404* case.


def test_wiki_history_view_of_never_created_page_is_404_html(client):
    resp = client.get("/wiki/never-created.md/history")
    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


def test_wiki_history_view_diff_with_unknown_version_renders_inline_error(client):
    # Distinct from the 404 case above: the page itself exists and its
    # history renders fine, only the requested diff version doesn't exist
    # -- history_view's own inline except VersionNotFoundError branch
    # (renders a <p class="meta"> note in place, not a full error_page,
    # since the rest of the history page is still valid).
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.get("/wiki/hello.md/history", params={"a": "1.0", "b": "9.9"})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert "9.9" in resp.text  # the VersionNotFoundError message names the bad version
    assert "History" in resp.text  # rest of the page still rendered


def test_wiki_version_view_of_never_created_page_is_404_html(client):
    resp = client.get("/wiki/never-created.md/versions/1.0")
    assert resp.status_code == 404
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


# A `_body_html(html)` helper -- `html.split("</style>", 1)[1]` -- used to sit
# here, to keep a `"X not in html"` check off the global stylesheet's own
# selector text (".shell-layout has-toc", "graph-focus-banner"). Round 56
# deleted it rather than repairing it: `base.html` links `wiki.css` now
# instead of inlining it, so a screen carries no `<style>` at all (the split
# raised IndexError) and the false positive it existed to prevent is gone
# with the bytes. Its two callers assert on the whole response again.
#
# The two helpers below are NOT the same thing and stay. They also exclude
# the SIDEBAR, which lists every page in the wiki on every screen -- that
# false positive is untouched by where the stylesheet lives.


def _page_wrap(html):
    # For screens other than the page view: those render into `.page-wrap`
    # and have no `<article id="page-content">` for _page_content below to
    # find. Same purpose -- exclude the sidebar (which lists every page in
    # the wiki) so a substring assertion means what it says.
    return html.split('<div class="page-wrap">', 1)[1].rsplit("</div>", 1)[0]


def _page_content(html):
    # The rendered page's own markup, with the sidebar (which lists every
    # page in the wiki, see views.py's _sidebar_html) excluded. A check like
    # `"wikilink-new" not in html` would otherwise false-positive on a
    # sidebar entry; scoping to the <article> the page body is rendered into
    # is what makes such an assertion mean what it says.
    return html.split('<article id="page-content">', 1)[1].split("</article>", 1)[0]


def _page_list_html(resp_text):
    # The sidebar nav (every screen now has one, see views.py's
    # _sidebar_html) lists *every* page regardless of the current view, so
    # a plain "X not in resp.text" check would false-positive on a page
    # that's correctly excluded from this screen's own filtered listing
    # but still shows up in the sidebar. Scope the assertion to just the
    # <ul class="page-list"> block these list-style views render.
    return resp_text.split('<ul class="page-list">', 1)[1].split("</ul>", 1)[0]


def test_tag_index_view(client):
    client.put("/pages/hello.md", json={"content": "#greeting hi\n"})
    client.put("/pages/other.md", json={"content": "no tags here\n"})
    resp = client.get("/tags/greeting")
    assert resp.status_code == 200
    list_html = _page_list_html(resp.text)
    assert ">hello<" in list_html
    assert ">other<" not in list_html


def test_tag_index_view_includes_frontmatter_tags(client):
    client.put("/pages/hello.md", json={"content": "---\ntags: [greeting]\n---\nhi\n"})
    client.put("/pages/other.md", json={"content": "no tags here\n"})
    resp = client.get("/tags/greeting")
    assert resp.status_code == 200
    list_html = _page_list_html(resp.text)
    assert ">hello<" in list_html
    assert ">other<" not in list_html


def test_tag_index_view_ignores_a_tag_hidden_inside_a_comment(client):
    # Regression test for a confirmed major round-27 audit finding: the
    # tag-index view is built on markup.extract_tags(), which used to scan
    # raw content for #tags without first stripping %%comment%% spans --
    # a #secrettag hidden inside a comment (rendered as nothing at all,
    # docs/SPEC.md Section 5.3.2) was still listed as a real tag here, with
    # no visible occurrence of it anywhere on the page that supposedly has it.
    client.put("/pages/hello.md", json={"content": "%% #secrettag %% no real tags in this page\n"})
    resp = client.get("/tags/secrettag")
    assert resp.status_code == 200
    list_html = _page_list_html(resp.text)
    assert ">hello<" not in list_html


def test_tag_index_view_works_for_nested_tag(client):
    # Regression test for a round-5 audit finding: #parent/child tags are
    # deliberately supported (the tag regex allows "/", see
    # test_markup.py::test_extract_tags), but the /tags/{tag} route only
    # ever matched a single path segment, so the link render_tag() itself
    # produced (/tags/project/sub) 404'd -- the tag rendered as a clickable
    # link to a page that could never exist. Route is now /tags/{tag:path}.
    client.put("/pages/hello.md", json={"content": "#project/sub hi\n"})
    resp = client.get("/tags/project/sub")
    assert resp.status_code == 200
    list_html = _page_list_html(resp.text)
    assert ">hello<" in list_html


def test_tag_index_view_rejects_an_empty_tag_segment(client):
    # Regression test for a confirmed minor round-29 audit finding: every
    # other {path}-shaped route in this app (/wiki/{path}, /pages/{path},
    # /assets/{path}) rejects an empty segment with 400 via a storage-
    # layer validation helper -- but tag_view() never validates its own
    # `tag` parameter at all (it's only ever used for an extract_tags()
    # set-membership test and an escaped href, never a filesystem path,
    # so nothing naturally raises for it). GET /tags (307-redirects to
    # /tags/) and GET /tags// used to silently 200 with a nonsensical
    # "<h1>#</h1>" page instead of the 400 every sibling route produces
    # for the identical shape of input.
    resp = client.get("/tags/")
    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/html")  # HTML shell, not raw JSON
    assert "tag must not be empty" in resp.text

    # The redirect-then-empty-path case (GET /tags with no trailing slash)
    # must reach the identical 400, not a stray 200 along the way.
    redirected = client.get("/tags", follow_redirects=True)
    assert redirected.status_code == 400


def test_tag_index_view_rejects_a_trailing_slash_on_an_otherwise_real_tag(client):
    # Regression test for a confirmed round-37 audit finding: the round-29
    # fix right above only ever catches a WHOLLY empty tag -- a trailing
    # slash appended to a real, populated tag's own URL silently rendered
    # the exact same "No pages tagged." a genuinely empty tag gets, since
    # `{tag:path}` captures "realtag/" (not "realtag") as literal tag text,
    # which then matches nothing in extract_tags(). Verified live before
    # this fix: /tags/realtag (no slash) correctly listed the page while
    # /tags/realtag/ (one extra slash) silently claimed zero results for
    # the identical, real tag.
    client.put("/pages/hello.md", json={"content": "#realtag hi\n"})
    ok = client.get("/tags/realtag")
    assert ok.status_code == 200
    assert ">hello<" in _page_list_html(ok.text)

    resp = client.get("/tags/realtag/")
    assert resp.status_code == 400
    assert resp.headers["content-type"].startswith("text/html")
    # The full phrase, not the bare word "empty". wiki.css carries "this is
    # empty page", "a silently empty gap" and `.empty-state`, and it was
    # inlined into every response, so the short check passed for any 400 body
    # at all (found auditing this in round 47). Round 56 linked that sheet, so
    # the words no longer reach the response -- the full phrase stays because
    # it is what this test means, not because it is the only thing that works
    # today.
    assert "must not contain an empty" in resp.text


def test_tag_index_view_rejects_an_embedded_double_slash(client):
    # Companion to the trailing-slash case above -- "/tags/real//tag"
    # ({tag:path} -> "real//tag") is the same empty-segment shape, just in
    # the middle instead of at the end, and used to silently 200 with an
    # empty result the same way.
    resp = client.get("/tags/real//tag")
    assert resp.status_code == 400
    assert "must not contain an empty" in resp.text


def test_tag_index_view_rejects_a_bare_double_slash(client):
    # /tags// -> tag == "/" -- non-empty (so the plain `not tag` check
    # doesn't catch it) but still a single empty '/'-segment on each side.
    # Explicitly named in the round-29 comment as a case that "used to
    # silently 200" but never actually covered by a test until now (found
    # auditing this in round 37).
    resp = client.get("/tags//")
    assert resp.status_code == 400
    assert "must not contain an empty" in resp.text


def test_tag_index_view_skips_a_page_deleted_mid_scan(client, monkeypatch: pytest.MonkeyPatch):
    """Regression test for the confirmed GPC-188 round-3 audit finding:
    tag_view() iterates storage.list_page_paths() and then calls
    read_page() on each one, with no lock spanning the two calls -- a page
    deleted by a concurrent request in that window used to raise an
    uncaught PageNotFoundError, which fell through to the app-wide JSON
    handler and broke out of the wiki UI shell for the *whole* tag index,
    not just the vanished page. Simulates the race directly (no real
    concurrency needed) by monkeypatching read_page to raise for one
    specific path."""
    client.put("/pages/hello.md", json={"content": "#greeting hi\n"})
    client.put("/pages/vanishes.md", json={"content": "#greeting also tagged\n"})

    original_read_page = LocalFileStorage.read_page

    def flaky_read_page(self, path):
        if path == "vanishes.md":
            raise PageNotFoundError(path)
        return original_read_page(self, path)

    monkeypatch.setattr(LocalFileStorage, "read_page", flaky_read_page)

    resp = client.get("/tags/greeting")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    list_html = _page_list_html(resp.text)
    assert ">hello<" in list_html
    assert ">vanishes<" not in list_html


def test_recent_changes_page_view(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/recent-changes-page")
    assert resp.status_code == 200
    # Scoped for the same reason test_wiki_list_view is -- see
    # _page_list_html's docstring.
    assert ">hello<" in _page_list_html(resp.text)


def test_graph_page_view_embeds_node_and_edge_data(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    client.put("/pages/world.md", json={"content": "See [[hello]] and [[missing]].\n"})

    resp = client.get("/graph-page")
    assert resp.status_code == 200
    assert '<div id="graph-cy"' in resp.text
    # Scoped to the GRAPH_DATA script, not the whole response: "hello.md"
    # also appears in the sidebar nav (every screen has one now) regardless
    # of whether GRAPH_DATA embedding itself works, so an unscoped check
    # wouldn't actually verify this route's own node/edge embedding.
    graph_data = resp.text.split("const GRAPH_DATA = ", 1)[1].split(";\n", 1)[0]
    assert "hello.md" in graph_data
    assert "missing" in graph_data


def test_graph_page_view_empty_wiki_does_not_error(client):
    resp = client.get("/graph-page")
    assert resp.status_code == 200
    assert '<div id="graph-cy"' in resp.text


def test_graph_script_hreffor_md_suffix_check_is_case_insensitive():
    # Regression test for a confirmed major round-17 audit finding:
    # _GRAPH_SCRIPT's hrefFor() re-derives an unresolved node's href via a
    # bare JS `.endsWith(".md")`, unlike the server-side
    # markup.normalize_wikilink_target() that produced the `path` value
    # it's checking, which does the identical check case-INsensitively
    # (`target.lower().endswith(".md")`) specifically so a target like
    # "Weird.MD" is left unchanged rather than doubled into "Weird.MD.md".
    # For path="Weird.MD", the bare .endsWith(".md") is false (case
    # mismatch), so it appended a second suffix -- a different, wrong URL
    # from what the rendered page's own wikilink and this same graph
    # page's own fallback list produce for the identical node. This is a
    # source-content assertion (the JS itself only runs in a browser, not
    # under pytest) -- verified live via Playwright against a running
    # instance during development; see this fix's own comment in views.py
    # for the full reasoning.
    from moziwiki.templating import _GRAPH_JS as _GRAPH_SCRIPT

    href_for_body = _GRAPH_SCRIPT.split("function hrefFor(node) {", 1)[1].split("\n  }\n", 1)[0]
    assert "path.toLowerCase().endsWith(" in href_for_body
    assert "!path.endsWith(" not in href_for_body


def test_graph_script_hide_orphans_exempts_the_focus_node():
    # Regression test for a confirmed LOW round-42 audit finding:
    # refreshVisibility()'s orphan check (`hideOrphansCheckbox.checked &&
    # n.data("linkDegree") === 0`) used to apply unconditionally, with no
    # awareness that the FOCUS/root node of a local graph
    # (`/graph-page?focus=<path>`) should never be treated as an ordinary
    # orphan -- viewing the local graph around a page that itself has
    # zero link-degree (no incoming/outgoing wikilinks -- only tags, or a
    # genuinely isolated page) and toggling "Hide orphans" hid the FOCUS
    # node itself, leaving both the Cytoscape canvas and its keyboard-
    # accessible fallback list (syncFallbackListVisibility() mirrors
    # canvas display 1:1) completely empty, while the "Local graph around
    # X" banner and depth control still rendered as if a graph were
    # present. Fixed by exempting `focusRootId` (the focus node's own
    # element id, computed once the same way computeFocusSet() derives
    # it) from the orphan check.
    #
    # Source-content assertion (the JS itself only runs in a browser, not
    # under pytest, matching this file's own established pattern for
    # _GRAPH_SCRIPT fixes -- see the sibling test above) -- verified live
    # via Playwright against a running instance during development: an
    # isolated (zero-degree) page's local graph kept its focus node
    # visible (both on the canvas and in the fallback list) after
    # checking "Hide orphans", while the SAME toggle on the whole-graph
    # (no-focus) view still correctly hid it as a genuine orphan.
    from moziwiki.templating import _GRAPH_JS as _GRAPH_SCRIPT

    refresh_visibility_body = _GRAPH_SCRIPT.split("function refreshVisibility() {", 1)[1].split("\n  }\n", 1)[0]
    assert 'n.id() !== focusRootId && n.data("linkDegree") === 0' in refresh_visibility_body
    assert "const focusRootId = GRAPH_DATA.focus" in _GRAPH_SCRIPT


def test_graph_page_view_escapes_page_path_for_script_embedding(client):
    """Same XSS concern json_for_script exists for on the edit page (see its
    docstring): a page path is otherwise-unrestricted text that could contain
    "</script>" and break out of the inline <script> block this view embeds
    GRAPH_DATA in.

    For rounds this test wrote the payload page, fetched the view and then
    asserted nothing but `resp.status_code == 200` -- which is what the route
    returns whether the path is escaped or emitted raw, so the test named for
    the escaping never looked at it. The one binding assertion in this family
    (`"</script><img" not in resp.text`) sat at the end of the depth-clamp test
    below, whose wiki contains only `hello.md`; the payload string was not in
    that response for any implementation of json_for_script, so it could not
    fail either. It moved here, where the payload really is on the page.
    """
    path = "weird</script><img src=x onerror=alert(1)>.md"
    client.put(f"/pages/{quote(path)}", json={"content": "hi\n"})

    resp = client.get("/graph-page")
    assert resp.status_code == 200
    assert "</script><img" not in resp.text
    graph_data = resp.text.split("const GRAPH_DATA = ", 1)[1].split(";\n", 1)[0]
    # Escaped, and still the same path once JS parses the literal back out --
    # the escaping has to neutralize the tokenizer without changing the value.
    assert "\\u003c/script\\u003e" in graph_data
    assert path in json.loads(graph_data)["nodes"]


def test_json_for_script_escapes_the_three_characters_a_script_block_ends_on():
    """The escaping itself, pinned as an exact string.

    `json_for_script()` is this codebase's declared script-block trust boundary
    -- AGENTS.md, `views.py`'s module docstring, `edit_page.html` and
    `graph.html` all name it as the single audited definition -- and it returns
    `Markup`, so autoescape is deliberately off and its `.replace()` calls are
    the only thing between an attacker-controlled page path and a breakout.

    Nothing asserted them. Replacing all three of `<`/`>`/`&` with no-ops left
    the entire suite green (measured, round 50) while `/graph-page` and
    `/wiki/{path}/edit` both emitted the payload raw. The two views are covered
    end-to-end above and in the edit-page tests; this is the definition itself,
    written out rather than derived from the replacements, so a "simplification"
    to `Markup(json.dumps(value))` fails here first.
    """
    from moziwiki.templating import json_for_script

    assert str(json_for_script("</script><img src=x onerror=alert(1)>")) == (
        '"\\u003c/script\\u003e\\u003cimg src=x onerror=alert(1)\\u003e"'
    )
    # `&` is the third: `&lt;/script&gt;` is a raw `<` again the moment the
    # value passes through anything that unescapes HTML entities.
    assert str(json_for_script("&amp;")) == '"\\u0026amp;"'
    # `<!--` opens an HTML comment the tokenizer honours inside `<script>`.
    assert str(json_for_script("<!--")) == '"\\u003c!--"'
    # U+2028/U+2029 end a JS line even inside a string literal.
    assert str(json_for_script("a\u2028b\u2029c")) == '"a\\u2028b\\u2029c"'
    # And every one of them parses back out as the value that went in.
    for value in ("</script><img src=x onerror=alert(1)>", "&amp;", "<!--", "a\u2028b\u2029c"):
        assert json.loads(str(json_for_script(value))) == value


# -- graph-page interactive controls (Cytoscape.js toolbar) --------------------


def test_graph_page_view_renders_all_toolbar_controls(client):
    resp = client.get("/graph-page")
    for control_id in (
        "graph-search",
        "graph-show-tags",
        "graph-hide-orphans",
        "graph-repel",
        "graph-link-dist",
        "graph-depth-control",
        "graph-depth-down",
        "graph-depth-value",
        "graph-depth-up",
        "graph-fit",
    ):
        assert f'id="{control_id}"' in resp.text, control_id


def test_graph_page_view_no_focus_hides_depth_control(client):
    resp = client.get("/graph-page")
    assert 'id="graph-depth-control" style="display: none"' in resp.text
    # Checks the opening tag, not the bare class name. The stylesheet that
    # carried `graph-focus-banner` as a selector is linked rather than
    # inlined since round 56, so an unscoped check would no longer find it
    # there -- but the opening tag is what this test means, so it keeps
    # asserting that and does not go looking for a weaker spelling.
    assert '<p class="graph-focus-banner">' not in resp.text


def test_graph_page_view_focus_shows_banner_and_reveals_depth_control(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/graph-page", params={"focus": "hello.md"})
    assert 'class="graph-focus-banner"' in resp.text
    assert ">hello<" in resp.text.split('class="graph-focus-banner"', 1)[1].split("</p>", 1)[0]
    # focus is valid, so unlike the no-focus case the depth stepper isn't
    # hidden -- see graph_view()'s `style="display: none"` only appearing
    # in the static shell, not the (empty at this point) JS-populated state.
    graph_data = resp.text.split("const GRAPH_DATA = ", 1)[1].split(";\n", 1)[0]
    assert '"focus":"hello.md"' in graph_data.replace(" ", "")


def test_graph_page_view_focus_on_nonexistent_page_falls_back_to_full_graph(client):
    # graph_view()'s `focus if focus and (focus in graph.nodes or focus in
    # graph.unresolved) else None` fallback -- a focus target that matches
    # no real or unresolved-linked page shouldn't silently pass through.
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/graph-page", params={"focus": "does-not-exist.md"})
    # The opening tag, not the bare class name -- same reason as the
    # no-focus test above, and the same note about round 56 linking the
    # stylesheet that used to make the unscoped check vacuous.
    assert '<p class="graph-focus-banner">' not in resp.text
    graph_data = resp.text.split("const GRAPH_DATA = ", 1)[1].split(";\n", 1)[0]
    assert '"focus":null' in graph_data.replace(" ", "")


def test_graph_page_view_focus_on_unresolved_target_is_accepted(client):
    # An unresolved wikilink target (a page that doesn't exist yet, but is
    # linked to) is a valid focus node too -- it's still a node in the
    # graph (see storage.get_link_graph's `unresolved`), just a dashed one.
    client.put("/pages/hello.md", json={"content": "See [[missing]].\n"})
    # "missing.md", not "missing" -- get_link_graph normalizes an
    # unresolved target's ".md" suffix (round-7 audit fix), so that's what
    # actually appears in graph.unresolved and what `?focus=` has to match.
    resp = client.get("/graph-page", params={"focus": "missing.md"})
    assert 'class="graph-focus-banner"' in resp.text


def test_graph_page_view_depth_is_clamped_to_1_through_6(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    for requested, expected in ((0, 1), (-5, 1), (2, 2), (6, 6), (99, 6)):
        resp = client.get("/graph-page", params={"focus": "hello.md", "depth": requested})
        graph_data = resp.text.split("const GRAPH_DATA = ", 1)[1].split(";\n", 1)[0]
        assert f'"depth":{expected}' in graph_data.replace(" ", ""), requested
    # No breakout assertion here: this fixture's wiki holds only `hello.md`, so
    # one could not fail. It lives in the escaping test above, on a response
    # that really carries the payload.


def test_graph_page_view_non_integer_depth_renders_html_not_raw_422_json(client):
    # Regression test for a confirmed minor round-18 audit finding: `depth`
    # used to be typed `int`, the ONLY query param in this router that
    # wasn't a plain `str` -- FastAPI/Pydantic validates a declared `int`
    # param BEFORE the route body ever runs, entirely bypassing this
    # file's own try/except machinery, so `?depth=abc` 422'd with a bare
    # `{"detail": ...}` JSON body (moziwiki/errors.py's app-wide
    # RequestValidationError handler) -- no page_shell/nav/styling at
    # all, unlike every other error path in this file. Now parsed
    # manually with the same lenient "fall back to the default" (not a
    # hard error) philosophy the existing out-of-range-depth clamping
    # already uses.
    for bad_depth in ("abc", "3.5", "", "NaN"):
        resp = client.get("/graph-page", params={"depth": bad_depth})
        assert resp.status_code == 200, bad_depth
        assert resp.headers["content-type"].startswith("text/html"), bad_depth
        assert '<div id="graph-cy"' in resp.text, bad_depth


def _graph_meta_text(html: str) -> str:
    return html.split('<p class="meta">', 1)[1].split("</p>", 1)[0]


def test_graph_page_view_meta_line_is_scoped_to_the_local_focus_graph(client):
    # Regression test for a confirmed LOW round-38 audit finding: the
    # "N pages · M links" summary line always rendered from the FULL,
    # unscoped graph, regardless of whether ?focus=/&depth= narrowed the
    # canvas/fallback list to a local N-hop neighborhood -- every other
    # piece of this screen (the canvas, the accessible fallback list, the
    # "Local graph around X" banner) was already scoped, just not this
    # one line, so a user following a "Local graph" link saw a
    # handful-of-nodes canvas with whole-wiki totals printed directly
    # above it.
    client.put("/pages/hello.md", json={"content": "See [[a]] and [[b]].\n"})
    client.put("/pages/a.md", json={"content": "nothing here\n"})
    client.put("/pages/b.md", json={"content": "nothing here either\n"})
    client.put("/pages/unrelated.md", json={"content": "lonely, no links to/from hello.md\n"})

    full = client.get("/graph-page")
    assert _graph_meta_text(full.text) == "4 pages · 2 links"

    local = client.get("/graph-page", params={"focus": "hello.md", "depth": 1})
    # hello.md + its two 1-hop neighbors (a.md, b.md) -- "unrelated.md" is
    # correctly excluded, and both edges stay in scope since both of
    # their endpoints (hello.md<->a.md, hello.md<->b.md) are.
    assert _graph_meta_text(local.text) == "3 pages · 2 links"


def test_graph_page_view_meta_line_excludes_a_neighbor_beyond_the_local_depth(client):
    # Companion to the test above: a page reachable only through a node
    # OUTSIDE the current depth radius must not be counted either -- not
    # just simple "is it linked at all" membership.
    client.put("/pages/hello.md", json={"content": "See [[mid]].\n"})
    client.put("/pages/mid.md", json={"content": "See [[far]].\n"})
    client.put("/pages/far.md", json={"content": "nothing here\n"})

    depth1 = client.get("/graph-page", params={"focus": "hello.md", "depth": 1})
    assert _graph_meta_text(depth1.text) == "2 pages · 1 links"  # hello.md, mid.md -- far.md is 2 hops away

    depth2 = client.get("/graph-page", params={"focus": "hello.md", "depth": 2})
    assert _graph_meta_text(depth2.text) == "3 pages · 2 links"


def test_graph_page_view_meta_line_unresolved_count_is_also_scoped(client):
    # The "· K not created yet" note is part of the same summary line and
    # built from the same local_node_set -- must scope identically, not
    # stay a separate whole-wiki count while pages/links get fixed.
    client.put("/pages/hello.md", json={"content": "See [[missing1]].\n"})
    client.put("/pages/other.md", json={"content": "See [[missing2]].\n"})

    full = client.get("/graph-page")
    assert _graph_meta_text(full.text) == "2 pages · 2 links · 2 not created yet"

    local = client.get("/graph-page", params={"focus": "hello.md", "depth": 1})
    assert _graph_meta_text(local.text) == "1 pages · 1 links · 1 not created yet"


def test_graph_page_view_meta_line_shows_whole_wiki_totals_without_focus(client):
    # Regression guard: the fix above must not affect the un-scoped,
    # no-focus case -- still the full wiki's real totals.
    client.put("/pages/a.md", json={"content": "See [[b]].\n"})
    client.put("/pages/b.md", json={"content": "nothing here\n"})

    resp = client.get("/graph-page")
    assert _graph_meta_text(resp.text) == "2 pages · 1 links"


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


# -- regression tests for a round-5 audit finding: /assets/{path} served
# ANY file under WIKI_ROOT with a browser-guessed Content-Type and no
# Content-Disposition/nosniff, despite its own docstring claiming this is
# "static file serving for wiki-embedded images" -- a same-origin
# stored-XSS primitive for any .html/.svg/etc. file landing under
# WIKI_ROOT by the exact same "drop it in with Finder/Dropbox" workflow
# the module docstring describes as the normal way assets get there.


def test_asset_html_file_is_rejected_not_served(client, tmp_path):
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "evil.html").write_bytes(b"<script>alert(document.domain)</script>")

    resp = client.get("/assets/evil.html")

    assert resp.status_code == 404  # not served -- extension isn't in the image allowlist


def test_asset_svg_is_served_but_with_defense_in_depth_headers(client, tmp_path):
    # SVG stays servable (it's a real, documented, tested embed format --
    # see render.py's IMAGE_EXTENSIONS and the note-embed tests in
    # test_render.py), unlike .html above -- but SVG is XML and can itself
    # carry a <script>, which browsers execute if the URL is opened as a
    # top-level navigation or <iframe>/<object> (NOT via the <img> tag this
    # app actually uses to embed it). The defense here is response headers,
    # not content filtering: nosniff + a sandboxing CSP.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'
    (tmp_path / "wiki" / "picture.svg").write_bytes(svg)

    resp = client.get("/assets/picture.svg")

    assert resp.status_code == 200
    assert resp.content == svg  # still served -- this is a headers fix, not a content filter
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-security-policy"] == "sandbox"


def test_asset_png_is_still_served_normally(client, tmp_path):
    # Regression guard: the allowlist/headers fix above must not break the
    # actual, intended use case.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    resp = client.get("/assets/photo.png")

    assert resp.status_code == 200
    assert resp.content == b"fake png bytes"
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_page_view_resolves_a_subfolder_attachment_end_to_end(client, tmp_path):
    """The wiring, not the resolution: `views.py` has to actually hand the
    renderer an attachment list, and `/assets/*` has to actually serve what
    the renderer emits. Unit-testing the two halves separately would pass
    with nothing connecting them."""
    (tmp_path / "wiki" / "attachments").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "attachments" / "diagram.png").write_bytes(b"fake png bytes")

    client.put("/pages/Doc.md", json={"content": "# Doc\n\n![[diagram.png]]\n", "author": "alice"})

    page = client.get("/wiki/Doc.md")
    assert page.status_code == 200
    assert 'src="/assets/attachments/diagram.png"' in page.text

    # And the src the page emitted is one this app will actually serve.
    served = client.get("/assets/attachments/diagram.png")
    assert served.status_code == 200
    assert served.content == b"fake png bytes"


def test_asset_response_states_cache_control_rather_than_leaving_it_to_heuristics(client, tmp_path):
    # Without an explicit Cache-Control, a response carrying Last-Modified
    # falls into HEURISTIC freshness (RFC 9111 §4.2.2) -- commonly ~10% of
    # the file's age, so an attachment untouched for a year is reused from
    # cache for weeks without revalidating. This wiki's premise is that the
    # Vault changes underneath the app (Obsidian, a sync daemon), so
    # "replaced the diagram, the page still shows the old one, and nothing
    # says for how long" is exactly what that guess produces.
    #
    # `no-cache` means "store, but revalidate before reuse", not "don't
    # cache" -- affordable only because the conditional-GET handling makes
    # that revalidation a 304 rather than a re-transfer, which is why the
    # two are asserted together here.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    resp = client.get("/assets/photo.png")

    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-cache"
    assert "etag" in resp.headers  # the revalidation this makes cheap


def test_asset_304_repeats_the_security_headers(client, tmp_path):
    # The 304 branch is built by hand rather than by FileResponse, so the
    # nosniff/sandbox pair has to be repeated there explicitly or it becomes
    # a property of the 200 path only. A conforming HTTP cache would keep
    # them anyway (RFC 9111 §4.3.4: a 304 updates the stored headers it
    # carries and leaves the rest alone), so this closes a narrow gap, not a
    # gaping one -- but "narrow" is not "none": anything reading a 304 as a
    # complete header set rather than a delta over a stored entry would
    # otherwise see an SVG with no sandbox directive at all.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "picture.svg").write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')

    first = client.get("/assets/picture.svg")
    assert first.status_code == 200

    resp = client.get("/assets/picture.svg", headers={"If-None-Match": first.headers["etag"]})

    assert resp.status_code == 304
    assert resp.content == b""  # still no body -- RFC 7232 §4.1
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-security-policy"] == "sandbox"
    assert resp.headers["cache-control"] == "no-cache"


def test_asset_pdf_is_served_with_the_defense_in_depth_headers(client, tmp_path):
    """A PDF renders through the browser's own viewer, which is a document
    context -- so unlike an image it actually depends on the nosniff/sandbox
    pair rather than merely carrying it. Widening the allowlist without them
    would be handing out inline documents on the wiki's own origin."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "report.pdf").write_bytes(b"%PDF-1.4 fake")

    resp = client.get("/assets/report.pdf")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/pdf")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["content-security-policy"] == "sandbox"


def test_asset_audio_content_types_are_the_ones_browsers_play(client, tmp_path):
    """`mimetypes` gets every image right and three of these wrong -- `.m4a`
    guesses `audio/mp4a-latm`, a different container entirely. It matters
    because of `nosniff`: that header makes the declared type BINDING, so a
    wrong one is not cosmetic, the browser refuses to play the file instead
    of sniffing past the mistake."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    for name in ("a.m4a", "b.wav", "c.flac", "d.mp3"):
        (tmp_path / "wiki" / name).write_bytes(b"fake audio")

    types = {
        name: client.get(f"/assets/{name}").headers["content-type"] for name in ("a.m4a", "b.wav", "c.flac", "d.mp3")
    }

    assert types["a.m4a"].startswith("audio/mp4")
    assert types["a.m4a"] != "audio/mp4a-latm", "what mimetypes guesses, and what no browser plays"
    assert types["b.wav"].startswith("audio/wav")
    assert types["c.flac"].startswith("audio/flac")
    assert types["d.mp3"].startswith("audio/mpeg"), "mimetypes is right here; the override must not touch it"


def test_asset_video_still_supports_range_requests(client, tmp_path):
    """Seeking in a `<video>` is a Range request. The support was already
    there for images that never needed it; this is the format that does."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "clip.mp4").write_bytes(b"0123456789")

    resp = client.get("/assets/clip.mp4", headers={"Range": "bytes=2-5"})

    assert resp.status_code == 206
    assert resp.content == b"2345"


def test_asset_still_refuses_a_format_the_wiki_cannot_show(client, tmp_path):
    """The allowlist tracks what the renderer can display, not "binary files
    in general" -- widening it into a general download endpoint is a
    different decision from embedding, and not one D5 made.

    `sheet.xlsx` used to be in this list. It left on 2026-08-26 because the
    app learned to show one (`moziwiki/office.py`), which is D5's own test
    being satisfied rather than relaxed -- see
    `test_a_format_this_app_cannot_show_is_still_not_an_attachment`. The two
    legacy Office containers replace it here: nothing in this app can read a
    `.xls`, so serving one WOULD be the download endpoint D5 declined."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    for name in ("archive.zip", "legacy.xls", "legacy.doc", "notes.txt", "data.csv"):
        (tmp_path / "wiki" / name).write_bytes(b"payload")
        assert client.get(f"/assets/{name}").status_code == 404, name


def test_check_links_no_longer_calls_a_missing_pdf_a_missing_page(client, tmp_path):
    """The coupling §4.8 recorded, observed from the outside. While the
    renderer showed `![[report.pdf]]` as a missing note, reporting
    `report.pdf.md` was right; now that it renders a viewer, the same report
    would send an author off to write a page that must never exist."""
    body = client.post("/check-links", json={"content": "![[report.pdf]]\n"}).json()

    assert body["unresolved"] == [], "not a missing PAGE any more"
    assert body["unresolved_assets"] == ["report.pdf"]
    assert "report.pdf.md" not in str(body)


def test_asset_conditional_get_returns_304_when_if_none_match_matches(client, tmp_path):
    # Regression test for a confirmed MEDIUM round-44 audit finding:
    # GET /assets/{path} advertised ETag/Last-Modified via Starlette's own
    # FileResponse.set_stat_headers(), but never actually checked the
    # request's own If-None-Match/If-Modified-Since -- confirmed directly
    # reading FileResponse.__call__() (starlette/responses.py) that it
    # only ever understands Range/If-Range, never conditional-GET at all
    # -- so every request re-transferred the whole file with 200, even
    # when the client already had the current version cached.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    first = client.get("/assets/photo.png")
    assert first.status_code == 200
    etag = first.headers["etag"]

    resp = client.get("/assets/photo.png", headers={"If-None-Match": etag})
    assert resp.status_code == 304
    assert resp.content == b""  # RFC 7232 §4.1: a 304 MUST NOT carry a body
    # The validators must still be repeated on a 304 (RFC 7232 §4.1).
    assert resp.headers["etag"] == etag
    assert "last-modified" in resp.headers


def test_asset_conditional_get_returns_200_when_if_none_match_does_not_match(client, tmp_path):
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    resp = client.get("/assets/photo.png", headers={"If-None-Match": '"totally-different-etag"'})
    assert resp.status_code == 200
    assert resp.content == b"fake png bytes"


def test_asset_conditional_get_wildcard_if_none_match_returns_304(client, tmp_path):
    # RFC 7232 §3.2: the literal wildcard "*" matches any current
    # representation.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    resp = client.get("/assets/photo.png", headers={"If-None-Match": "*"})
    assert resp.status_code == 304


def test_asset_conditional_get_returns_304_when_if_modified_since_matches(client, tmp_path):
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    first = client.get("/assets/photo.png")
    last_modified = first.headers["last-modified"]

    resp = client.get("/assets/photo.png", headers={"If-Modified-Since": last_modified})
    assert resp.status_code == 304
    assert resp.content == b""


def test_asset_conditional_get_returns_200_when_if_modified_since_is_in_the_past(client, tmp_path):
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    resp = client.get("/assets/photo.png", headers={"If-Modified-Since": "Mon, 01 Jan 1990 00:00:00 GMT"})
    assert resp.status_code == 200
    assert resp.content == b"fake png bytes"


def test_asset_conditional_get_if_none_match_takes_precedence_over_if_modified_since(client, tmp_path):
    # RFC 7232 §6: a recipient MUST ignore If-Modified-Since when
    # If-None-Match is present in the same request. A non-matching
    # If-None-Match must force a normal 200 even when If-Modified-Since
    # alone would have been satisfied.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    first = client.get("/assets/photo.png")
    last_modified = first.headers["last-modified"]

    resp = client.get(
        "/assets/photo.png",
        headers={"If-None-Match": '"totally-different-etag"', "If-Modified-Since": last_modified},
    )
    assert resp.status_code == 200
    assert resp.content == b"fake png bytes"


def test_asset_conditional_get_malformed_if_modified_since_falls_back_to_200(client, tmp_path):
    # A client sending a garbage If-Modified-Since is its own problem --
    # the safe fallback (serve normally) must never turn into a 500.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    resp = client.get("/assets/photo.png", headers={"If-Modified-Since": "not a valid http-date"})
    assert resp.status_code == 200
    assert resp.content == b"fake png bytes"


def test_asset_in_permission_denied_directory_is_404_not_500(client, tmp_path):
    # Regression test for a confirmed round-9 audit finding: Path.is_file()
    # only swallows OSErrors shaped like "doesn't exist" (ENOENT/ENOTDIR/
    # EBADF/ELOOP) and re-raises everything else, including EACCES/
    # PermissionError -- e.g. a containing directory with restrictive
    # permissions, a realistic scenario for a Dropbox/JuiceFS-synced or
    # admin-locked-down subtree. Left uncaught, this crashed to a bare,
    # unmapped 500 instead of this route's usual 404 (same "don't hand out
    # an existence oracle" treatment a disallowed extension already gets).
    restricted = tmp_path / "wiki" / "restricted"
    restricted.mkdir(parents=True, exist_ok=True)
    (restricted / "photo.png").write_bytes(b"fake png bytes")
    os.chmod(restricted, 0o000)
    try:
        resp = client.get("/assets/restricted/photo.png")
    finally:
        # Restore permissions before pytest's own tmp_path cleanup tries to
        # remove this directory -- an inaccessible dir left behind would
        # break teardown, not just this test. ruff's S103 (permissive-mode)
        # check is aimed at production code writing files real users can
        # reach; this is test-only cleanup on a pytest tmp_path directory.
        os.chmod(restricted, 0o755)  # noqa: S103

    assert resp.status_code == 404
    assert isinstance(resp.json()["detail"], str)


# -- regression tests for a confirmed round-37 audit finding: the route used
# to only call Path.is_file() and then hand FileResponse a bare path.
# FileResponse left to take its own stat_result takes it much later, at
# ASGI-send time -- well after this request's whole response-building/
# dependency/middleware pipeline has already run -- so a file deleted
# in that window (a concurrent delete_page(), a sync tool removing it,
# etc.) surfaced as an uncaught RuntimeError deep inside Starlette instead
# of this API's usual {"detail": ...} JSON shape (a bare "Internal Server
# Error" text/plain 500). The route now takes its own stat() once and hands
# the result straight to FileResponse, which skips its own separate,
# later stat entirely.


def test_get_asset_hands_file_response_its_own_stat_result(tmp_path):
    # Whitebox check on the route function itself (rather than an HTTP
    # round-trip): the returned FileResponse must carry a non-None
    # stat_result, which is what makes FileResponse.__call__() skip its own
    # (much later, wider-window) os.stat() call.
    from starlette.requests import Request

    from moziwiki.routers.assets import get_asset

    wiki_root = tmp_path / "wiki"
    wiki_root.mkdir()
    (wiki_root / "photo.png").write_bytes(b"fake png bytes")
    storage = LocalFileStorage(root=wiki_root)
    # A bare, header-less request -- round 44's own conditional-GET fix
    # (If-None-Match/If-Modified-Since) added a `request` parameter to
    # this route; no conditional header here means the ordinary,
    # non-304 FileResponse path this test is actually checking.
    request = Request(scope={"type": "http", "method": "GET", "headers": []})

    response = get_asset("photo.png", request, storage)

    assert response.stat_result is not None
    assert response.stat_result.st_size == len(b"fake png bytes")


def test_asset_route_serves_normally_when_file_response_gets_a_stat_result(client, tmp_path):
    # End-to-end companion to the whitebox test above: confirms the fix
    # doesn't just look right in isolation but produces a normal,
    # unaffected 200 through the full HTTP stack -- FileResponse consuming
    # the stat_result we hand it rather than silently falling back to
    # taking (and needing) its own.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"fake png bytes")

    resp = client.get("/assets/photo.png")

    assert resp.status_code == 200
    assert resp.content == b"fake png bytes"
    assert resp.headers["content-length"] == str(len(b"fake png bytes"))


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


# -- shell chrome: the page list + the "on this page" TOC ----------------------
# (AxFlow/Nextra docs-site structure -- see templates.py's page_shell and
# routers/views.py's _sidebar_html/_toc_html)


def test_sidebar_lists_every_page_on_every_screen(client):
    # Every shell_wiki(...) call site in views.py, not just a sample --
    # this used to cover 4 of the 8 routes that actually render a sidebar,
    # which the name implied but didn't deliver. the search joined the
    # list in round 47: there are NINE such routes, and search_view was the
    # missing one, and dropping the sidebar from it left the whole suite
    # green with the search screen rendering no left nav at all.
    client.put("/pages/hello.md", json={"content": "#demo hi\n"})
    client.put("/pages/world.md", json={"content": "hi\n"})
    for url in (
        "/wiki",
        "/wiki/hello.md",
        "/wiki/hello.md/edit",
        "/wiki/hello.md/history",
        "/wiki/hello.md/versions/1.0",
        "/tags/demo",
        "/recent-changes-page",
        "/wiki?action=titlesearch",
        "/wiki?action=fullsearch&value=hello",
        "/graph-page",
    ):
        resp = client.get(url)
        assert 'class="sidebar"' in resp.text, url
        assert ">hello<" in resp.text, url
        assert ">world<" in resp.text, url


def test_sidebar_highlights_current_page_only(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    client.put("/pages/world.md", json={"content": "hi\n"})
    resp = client.get("/wiki/hello.md")
    sidebar = resp.text.split('class="sidebar" aria-label="Pages">', 1)[1].split("</nav>", 1)[0]
    assert '<a class="active" aria-current="page" href="/wiki/hello">hello</a>' in sidebar
    assert '<a href="/wiki/world">world</a>' in sidebar  # no active class


def test_sidebar_current_page_link_has_aria_current_for_screen_readers(client):
    # Regression test for a confirmed LOW round-44 audit finding: the
    # sidebar's `active` class (templates.py) is CSS-only -- its visual
    # highlight means nothing to assistive tech -- so a screen-reader user
    # browsing the sidebar had no way to tell which link, if any,
    # represented the page they were already on, unlike a sighted user
    # glancing at the highlighted row. `aria-current="page"` is the
    # standard WAI-ARIA way to expose that same "you are here" state; it
    # must appear on the current page's own link and nowhere else.
    client.put("/pages/hello.md", json={"content": "hi\n"})
    client.put("/pages/world.md", json={"content": "hi\n"})
    resp = client.get("/wiki/hello.md")
    sidebar = resp.text.split('class="sidebar" aria-label="Pages">', 1)[1].split("</nav>", 1)[0]
    assert 'aria-current="page"' in sidebar
    assert sidebar.count('aria-current="page"') == 1
    assert '<a class="active" aria-current="page" href="/wiki/hello">hello</a>' in sidebar
    assert '<a href="/wiki/world">world</a>' in sidebar  # no aria-current


def test_sidebar_groups_nested_pages_under_collapsible_folder(client):
    client.put("/pages/notes/hello.md", json={"content": "hi\n"})
    resp = client.get("/wiki")
    sidebar = resp.text.split('class="sidebar" aria-label="Pages">', 1)[1].split("</nav>", 1)[0]
    assert '<details open data-folder="notes"><summary>notes</summary>' in sidebar
    assert '<a href="/wiki/notes/hello">hello</a>' in sidebar  # leaf shows filename, not full path


def test_sidebar_folder_carries_full_path_not_just_its_own_segment(client):
    # templates/js/sidebar.js keys the reader's saved collapse state on
    # `data-folder`, so the same leaf name at two different depths
    # ("notes/2026" vs "archive/2026") must NOT share a key -- collapsing one
    # would otherwise collapse the other on the next page load.
    client.put("/pages/notes/2026/hello.md", json={"content": "hi\n"})
    client.put("/pages/archive/2026/old.md", json={"content": "hi\n"})
    resp = client.get("/wiki")
    sidebar = resp.text.split('class="sidebar" aria-label="Pages">', 1)[1].split("</nav>", 1)[0]
    assert 'data-folder="notes"' in sidebar
    assert 'data-folder="notes/2026"' in sidebar
    assert 'data-folder="archive"' in sidebar
    assert 'data-folder="archive/2026"' in sidebar


def test_sidebar_folders_render_open_so_no_js_readers_see_every_page(client):
    # The persistence script only ever CLOSES folders (see sidebar.js's
    # "only collapsed paths are stored" comment); the expanded state has to
    # stay in the server markup, or a reader with JS off gets a sidebar whose
    # nested pages are unreachable.
    client.put("/pages/notes/hello.md", json={"content": "hi\n"})
    resp = client.get("/wiki")
    sidebar = resp.text.split('class="sidebar" aria-label="Pages">', 1)[1].split("</nav>", 1)[0]
    assert "<details open" in sidebar
    assert "<details data-folder" not in sidebar


def test_sidebar_collapse_state_script_ships_on_every_screen_with_a_sidebar(client):
    # Same route list as test_sidebar_lists_every_page_on_every_screen: the
    # script is what re-applies the saved collapse, so a screen that renders
    # the sidebar without it is a screen where every folder springs back open
    # -- which is the whole bug this replaced.
    client.put("/pages/notes/hello.md", json={"content": "#demo hi\n"})
    for url in (
        "/wiki",
        "/wiki/notes/hello.md",
        "/wiki/notes/hello.md/edit",
        "/wiki/notes/hello.md/history",
        "/wiki/notes/hello.md/versions/1.0",
        "/tags/demo",
        "/recent-changes-page",
        "/wiki?action=titlesearch",
        "/wiki?action=fullsearch&value=hello",
        "/graph-page",
    ):
        resp = client.get(url)
        assert resp.status_code == 200, url
        assert "wiki:sidebar:collapsed" in resp.text, url


def test_sidebar_collapse_script_absent_when_no_sidebar_is_rendered(client):
    # The no-storage error degrade (see error_response's `wiki=None`)
    # renders no nav at all, so the script has nothing to bind to and must
    # not ship either.
    from moziwiki.templating import error_response

    html = error_response(404, "not found").body.decode()
    assert 'class="sidebar"' not in html
    assert "wiki:sidebar:collapsed" not in html


def test_sidebar_escapes_page_path_for_html_embedding(client):
    path = "weird</script><img src=x onerror=alert(1)>.md"
    client.put(f"/pages/{quote(path)}", json={"content": "hi\n"})
    resp = client.get("/wiki")
    assert "</script><img" not in resp.text
    assert "&lt;/script&gt;" in resp.text


def test_sidebar_empty_wiki_shows_placeholder_not_error(client):
    resp = client.get("/wiki")
    assert resp.status_code == 200
    assert "No pages yet" in resp.text


def test_page_toc_lists_h2_and_h3_but_not_h1(client):
    client.put(
        "/pages/hello.md",
        json={"content": "# Title\n\n## Section One\n\n### Sub A\n\nbody\n\n## Section Two\n"},
    )
    resp = client.get("/wiki/hello.md")
    assert '<div class="page-toc">' in resp.text
    toc = resp.text.split('<div class="page-toc">', 1)[1].split("</div>", 1)[0]
    assert '<a href="#section-one">Section One</a>' in toc
    assert '<li class="toc-h3"><a href="#sub-a">Sub A</a></li>' in toc
    assert '<a href="#section-two">Section Two</a>' in toc
    assert "Title" not in toc  # h1 is the article's own heading, not repeated in the TOC


def test_page_toc_absent_when_page_has_no_headings(client):
    client.put("/pages/hello.md", json={"content": "just a paragraph, no headings\n"})
    resp = client.get("/wiki/hello.md")
    assert '<div class="page-toc">' not in resp.text


def test_page_toc_strips_inline_markup_from_heading_text(client):
    # The heading itself contains a wikilink; the TOC must not nest that
    # link's own <a> inside its own <a href="#...">, which is invalid HTML.
    client.put("/pages/hello.md", json={"content": "## See [[missing]] here\n"})
    resp = client.get("/wiki/hello.md")
    toc = resp.text.split('<div class="page-toc">', 1)[1].split("</div>", 1)[0]
    assert '<a href="#see-missing-here">See missing here</a>' in toc
    assert toc.count("<a ") == 1  # just the TOC's own anchor, not a nested wikilink anchor too


def test_page_toc_falls_back_to_alt_text_for_image_only_heading(client):
    # Regression test for a confirmed round-6 audit finding: a heading
    # whose only content is an image/embed stripped down to empty text and
    # got silently dropped from the TOC entirely -- even though the
    # heading itself renders fine and has a real, reachable `id`. Falling
    # back to the image's own `alt` text keeps the entry.
    client.put("/pages/hello.md", json={"content": "## ![[pic.png]]\n\nBody\n"})
    resp = client.get("/wiki/hello.md")
    assert '<div class="page-toc">' in resp.text
    toc = resp.text.split('<div class="page-toc">', 1)[1].split("</div>", 1)[0]
    assert '<a href="#picpng">pic.png</a>' in toc


def test_page_toc_falls_back_to_a_later_images_alt_text_when_the_first_images_alt_is_empty(client):
    # Regression test for a confirmed LOW round-39 audit finding: the
    # round-6 fix above only ever looked at the FIRST alt="..." match in
    # an image-only heading's raw inner HTML (_ALT_TEXT_RE.search()) -- a
    # heading with MORE than one image, where the first has an empty alt
    # (a legitimate, common choice for a purely decorative image) but a
    # LATER one has real, usable alt text, got dropped from the TOC
    # entirely even though the heading itself still renders fine with a
    # real, reachable id.
    client.put("/pages/hello.md", json={"content": "## ![](empty.png)![alt text](b.png)\n\nBody\n"})
    resp = client.get("/wiki/hello.md")
    assert '<div class="page-toc">' in resp.text
    toc = resp.text.split('<div class="page-toc">', 1)[1].split("</div>", 1)[0]
    assert ">alt text</a>" in toc


# -- shell layout: what the right column holds, and in which order ------------


def test_what_a_reader_does_with_a_page_is_above_it_and_the_lists_beside_it(client):
    client.put("/pages/hello.md", json={"content": "## One\n"})
    html = client.get("/wiki/hello").text
    above = [
        'id="backlinks-panel"',
        "/graph-page?focus=",
        "/hello/edit",
        "/untitled/edit",
        "/hello/history",
        "<article",
    ]
    beside = ["</article>", "</main>", '<aside class="page-aside">', 'class="page-toc"', 'class="sidebar"', "</aside>"]
    places = [html.index(mark) for mark in above + beside]
    assert places == sorted(places)


def test_screens_about_no_page_have_only_the_page_list_beside_them(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    for url in ("/wiki", "/recent-changes-page", "/graph-page", "/tags/demo"):
        aside = client.get(url).text.split('<aside class="page-aside">', 1)[1].split("</aside>", 1)[0]
        assert 'class="sidebar"' in aside, url
        assert "page-toc" not in aside, url
        assert 'id="backlinks-panel"' not in aside, url


def test_the_front_page_comes_first_in_the_page_list(client):
    for path in ("About.md", "FrontPage.md", "Home.md", "archive/Home.md", "archive/Apple.md"):
        client.put(f"/pages/{path}", json={"content": "hi\n"})
    sidebar = client.get("/wiki").text.split('class="sidebar" aria-label="Pages">', 1)[1].split("</nav>", 1)[0]
    links = re.findall(r'href="/wiki/([^"]+)"', sidebar)
    # Only at the top: a folder's own Home is a page like the others.
    assert links == ["Home", "FrontPage", "archive/Apple", "archive/Home", "About"]
    assert sidebar.count('class="front"') == 1


def test_the_page_list_is_folded_and_stops_after_twenty(client):
    for name in ("Home", *(f"p{i:02}" for i in range(18)), "notes/one"):
        client.put(f"/pages/{name}.md", json={"content": "hi\n"})

    def sidebar():
        return client.get("/wiki/Home").text.split('class="sidebar" aria-label="Pages">', 1)[1].split("</nav>", 1)[0]

    assert '<details class="sidebar-pages"><summary>Pages (20)</summary>' in sidebar()
    assert "sidebar-more" not in sidebar()
    client.put("/pages/zzz.md", json={"content": "hi\n"})
    links = re.findall(r'href="/wiki/([^"]+)"', sidebar())
    assert links == ["Home", "notes/one", *(f"p{i:02}" for i in range(18))]
    assert '<a class="sidebar-more" href="/all-pages">All 21 pages</a>' in sidebar()


def test_sections_lists_the_headings_a_page_shows_in_its_contents(client):
    body = (
        "---\ntitle: x\n---\n# Title\n\n## Same & `code`\n\n## Same & `code`\n\n> ### Quoted [[Other|label]]\n\n"
        "```\n## not a heading\n```\n\nSetext\n------\n\n#### Too deep\n\n![[Other]]\n\n## 한글 제목\n"
    )
    client.put("/pages/notes/hello.md", json={"content": body})
    client.put("/pages/Other.md", json={"content": "## Elsewhere\n"})
    found = {page["path"]: page for page in client.get("/sections").json()}

    assert found["notes/hello.md"]["url"] == "/wiki/notes/hello"
    sections = found["notes/hello.md"]["sections"]
    assert [s["text"] for s in sections] == ["Same & code", "Same & code", "Quoted label", "Setext", "한글 제목"]
    html = client.get("/wiki/notes/hello").text
    for section in sections:
        assert f'id="{section["id"]}"' in html
    assert len({s["id"] for s in sections}) == len(sections)
    assert [s["text"] for s in found["Other.md"]["sections"]] == ["Elsewhere"]


def test_sections_has_a_page_it_cannot_read_without_any(client, tmp_path):
    client.put("/pages/hello.md", json={"content": "## One\n"})
    (tmp_path / "wiki" / "broken.md").write_bytes(b"\xff\xfe## x\n")
    response = client.get("/sections")
    assert response.status_code == 200
    assert {page["path"]: len(page["sections"]) for page in response.json()} == {"broken.md": 0, "hello.md": 1}


def test_the_finder_ships_with_the_page_list(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    html = client.get("/wiki/hello").text
    # Hidden until its script runs: without one it would do nothing.
    assert re.search(r'<input type="search" class="sidebar-find"[^>]* hidden>', html)
    assert 'fetch("/sections")' in html


def test_shell_layout_has_no_sidebar_class_on_error_page_without_storage_context(client):
    # error_response() itself supports omitting `sidebar` (see its
    # signature), even though every current views.py call site does pass one
    # -- pin the no-sidebar degrade path directly at the templating layer so
    # a future call site that legitimately has no storage in scope doesn't
    # silently need to fake one.
    from moziwiki.templating import error_response

    # The raw error body, not a slice of it: since round 56 the shell links
    # the stylesheet instead of inlining it, so neither class name can reach
    # this response except from the layout div itself.
    html = error_response(404, "not found").body.decode()
    assert '<div class="shell-layout">' in html
    assert "has-sidebar" not in html
    assert "page-aside" not in html


# -- the global stylesheet is LINKED, not inlined (round 56) ------------------


def test_the_stylesheet_the_page_links_is_the_stylesheet_this_process_read(client):
    """Every screen links `templating.CSS_URL`, no screen carries the sheet's
    text, and that URL really serves the bytes this process read off disk.

    THIS TEST HAS A SECOND JOB, and it is the more important one. The CSS
    guards in this file and in tests/test_office_preview.py -- eight of them,
    every WCAG contrast pair among them (`--control-border`, `a.wikitag`,
    `a.wikilink-new`, `.callout-tip`, the form-control borders, the
    light-locked Office surface's alias resolution, `#wiki-author`'s
    width-only rule) -- assert properties of `templating._CSS`. Before round
    56 that string WAS the response: `base.html` inlined it, so any test that
    read the served page also read the stylesheet. Now it is a string this
    process happens to hold, and a page could link something else entirely
    with every one of those guards still green.

    So this is the ONE thread tying that string to the bytes a browser gets,
    and it has to stay a real GET compared byte-for-byte. Do NOT weaken it to
    "a `<link>` exists" or "the href starts with /static": either spelling
    passes while the mount serves a different directory, which is the exact
    failure mode `main.py` mounting `templating.STATIC_DIR` exists to make
    impossible -- and that failure is SILENT, because a 404 on a stylesheet
    link renders an unstyled page rather than an error.
    """
    from moziwiki import templating  # noqa: PLC0415

    client.put("/pages/hello.md", json={"content": "#demo hi [[Missing Page]]\n"})
    link = f'<link rel="stylesheet" href="{templating.CSS_URL}">'

    for url in (
        "/wiki",
        "/wiki/hello.md",
        "/wiki/hello.md/edit",
        "/wiki/hello.md/history",
        "/wiki/hello.md/versions/1.0",
        "/tags/demo",
        "/recent-changes-page",
        "/wiki?action=titlesearch",
        "/wiki?action=fullsearch&value=hello",
        "/graph-page",
        # The "this page does not exist yet" screen and a real error page --
        # `error.html` extends the same shell, and an unstyled error page is
        # the one a reader is least equipped to interpret.
        "/wiki/never-created.md",
        "/wiki/never-created.md/versions/1.0",
    ):
        resp = client.get(url)
        assert link in resp.text, url
        # A selector that exists ONLY in the stylesheet, never in markup: if
        # anything started inlining the sheet again, this is what comes back.
        assert "a.wikilink-new::after" not in resp.text, url
        # And exactly one link element for it, not two.
        assert resp.text.count(link) == 1, url

    served = client.get(templating.CSS_URL)
    assert served.status_code == 200
    assert served.headers["content-type"].startswith("text/css")
    assert served.text == templating._CSS


def test_the_global_stylesheet_answers_a_conditional_request(client):
    """The mount sends no `Cache-Control` -- deliberately, see `main.py` -- so
    the thing that keeps the ~55 KB off the wire on a repeat visit is
    revalidation, and revalidation is only cheap if it actually 304s.

    Asserted through the real app rather than trusted to StaticFiles: this is
    the entire performance claim of moving the sheet out of the response, and
    it depends on a header the mount is configured NOT to send plus one it
    sends by default.
    """
    from moziwiki import templating  # noqa: PLC0415

    first = client.get(templating.CSS_URL)
    assert first.status_code == 200
    assert "cache-control" not in first.headers, dict(first.headers)
    etag = first.headers["etag"]

    again = client.get(templating.CSS_URL, headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.content == b""


# -- StorageMisconfiguredError must render as HTML in every view (round-10 audit) --
# Regression tests for a confirmed round-10 audit finding: unlike
# InvalidPagePathError/PageEncodingError/StorageCorruptionError, none of
# this file's 8 HTML routes caught StorageMisconfiguredError, so a
# misconfigured WIKI_ROOT (e.g. pointed at a regular file) leaked raw
# application/json into every one of them instead of the styled
# error_page() shell.


@pytest.mark.parametrize(
    "url",
    [
        "/wiki",
        "/wiki/x.md/edit",
        "/wiki/x.md/history",
        "/wiki/x.md/versions/1.0",
        "/wiki/x.md",
        "/tags/foo",
        "/recent-changes-page",
        # `?q=` is required for the search screen to reach storage at all:
        # with a blank query search_view() skips search() by contract and
        # its only other read, the sidebar's, degrades to an error-state
        # sidebar rather than raising -- so the blank case is a
        # styled 200, not a 500. Added in round 47; this list, like the two
        # "on every screen" sidebar guards, had never covered the search.
        "/wiki?action=fullsearch&value=x",
        "/graph-page",
    ],
)
def test_storage_misconfigured_renders_html_not_json_in_every_view(client, tmp_path, url):
    (tmp_path / "wiki").write_text("I'm a file, not a directory")

    resp = client.get(url)

    assert resp.status_code == 500, url
    assert resp.headers["content-type"].startswith("text/html"), url
    assert '<div class="shell-layout' in resp.text, url


# -- StorageAccessError must render as HTML in every view (round-12 audit) --
# Regression tests for a confirmed round-12 audit finding: StorageAccessError
# (raised by _safe_exists() on a PermissionError -- since round 10) was never
# imported into views.py at all, so a permission-denied page leaked raw
# application/json into every one of this file's HTML routes that reads a
# page/its history, instead of the styled error_page() shell every sibling
# storage exception (StorageMisconfiguredError, StorageCorruptionError)
# already gets. Two separate parametrized cases because read_page() checks
# the *live page's* containing directory while get_history/get_version/
# diff_versions check the *history* (.srcs) directory instead -- a
# permission error in one doesn't necessarily reproduce it via the other.


@pytest.mark.parametrize("url", ["/wiki/locked/secret.md", "/wiki/locked/secret.md/edit"])
def test_storage_access_error_on_live_page_renders_html_not_json(client, tmp_path, url):
    client.put("/pages/locked/secret.md", json={"content": "secret\n"})
    locked_dir = tmp_path / "wiki" / "locked"
    os.chmod(locked_dir, 0o000)
    try:
        resp = client.get(url)
        assert resp.status_code == 500, url
        assert resp.headers["content-type"].startswith("text/html"), url
        assert '<div class="shell-layout' in resp.text, url
    finally:
        os.chmod(locked_dir, 0o755)  # noqa: S103 -- test-only cleanup, not production file permissions


@pytest.mark.parametrize("url", ["/wiki/locked/secret.md/history", "/wiki/locked/secret.md/versions/1.0"])
def test_storage_access_error_on_history_renders_html_not_json(client, tmp_path, url):
    client.put("/pages/locked/secret.md", json={"content": "secret\n"})
    locked_history_dir = tmp_path / "wiki" / ".srcs" / "locked"
    os.chmod(locked_history_dir, 0o000)
    try:
        resp = client.get(url)
        assert resp.status_code == 500, url
        assert resp.headers["content-type"].startswith("text/html"), url
        assert '<div class="shell-layout' in resp.text, url
    finally:
        os.chmod(locked_history_dir, 0o755)  # noqa: S103


def test_storage_access_error_in_tag_view_scan_skips_the_bad_page_not_the_whole_index(client, tmp_path):
    """Unlike the single-page routes above, tag_view() scans every page in
    the wiki -- a page whose OWN content becomes unreadable AFTER
    list_page_paths() already discovered it (a page-level permission
    change, not a whole-directory one -- see the round-40-specific test
    below for that DIFFERENT, whole-subtree scenario) must be silently
    skipped by tag_view()'s own read_page() loop (same as a page that
    vanished mid-scan already is), not take down the ENTIRE tag index for
    the whole wiki with an uncaught exception.

    Chmod's the FILE itself, not its containing directory -- found
    auditing this in round 40: this test used to chmod the DIRECTORY,
    which (with 0o000) denies listing it at all, a DIFFERENT failure now
    correctly caught earlier, inside list_page_paths() itself (round 40's
    own fix -- see that test), never reaching this loop's own
    StorageAccessError handling at all. Restricting the FILE's own
    permissions instead lets list_page_paths() succeed completely
    (listing/stat-ing a directory entry never needs READ permission on
    the entry's own content) while storage.read_page() -- which actually
    opens and reads that content -- fails, verified directly against the
    real LocalFileStorage that this exact combination reproduces "listed
    successfully, then fails when read" precisely."""
    client.put("/pages/locked/secret.md", json={"content": "#tagged\n"})
    client.put("/pages/open.md", json={"content": "#tagged\n"})
    secret_file = tmp_path / "wiki" / "locked" / "secret.md"
    os.chmod(secret_file, 0o000)
    try:
        resp = client.get("/tags/tagged")
        assert resp.status_code == 200
        assert ">open<" in resp.text
    finally:
        os.chmod(secret_file, 0o644)  # noqa: S103


def test_list_page_paths_raises_storage_access_error_for_an_entirely_unlistable_subtree(client, tmp_path):
    """Regression test for a confirmed MEDIUM round-40 audit finding:
    list_page_paths() used to walk the tree via `self.root.rglob("*.md")`,
    whose underlying directory walk SILENTLY swallows any OSError
    encountered while `os.scandir()`-ing a directory -- an entire
    subdirectory losing READ permission (not just execute -- see the test
    above for that narrower, already-handled case) made every page under
    it silently vanish from every listing-based route (GET /pages, the
    sidebar on every HTML page, GET /recent-changes, backlinks, the graph
    view) with ZERO indication anything was wrong, even though the page
    stayed fully readable/writable by direct path the whole time. Fixed
    by switching to a walk with an `onerror`, which surfaces the SAME
    OSError scandir() itself raises instead of swallowing it, mapped to
    the same StorageAccessError (500) every other permission failure on
    this class already produces."""
    client.put("/pages/locked/secret.md", json={"content": "#tagged\n"})
    client.put("/pages/open.md", json={"content": "#tagged\n"})
    locked_dir = tmp_path / "wiki" / "locked"
    os.chmod(locked_dir, 0o000)  # neither listable nor traversable
    try:
        resp = client.get("/tags/tagged")
        assert resp.status_code == 500
        assert resp.headers["content-type"].startswith("text/html")
    finally:
        os.chmod(locked_dir, 0o755)  # noqa: S103


# -- StorageMisconfiguredError leaking from post-initial-try calls (round-13 audit) --
# Regression tests for a confirmed round-13 audit finding: every route's
# *first* storage call was already guarded against StorageMisconfiguredError
# (rounds 10/11), but several routes make FURTHER storage calls afterward --
# most commonly the final `sidebar=_sidebar_html(...)` in each route's own
# success-path return, since _sidebar_html() itself calls
# list_page_paths() -- that were left unguarded. A WIKI_ROOT that becomes
# unusable strictly AFTER the first call already succeeded (not a
# persistently-broken root present from the start, which every route's
# first-call guard already covers) used to leak the app-wide raw-JSON 500
# instead of the styled error_page()/page_shell() HTML shell.


def test_sidebar_html_degrades_gracefully_when_storage_becomes_misconfigured(client, monkeypatch):
    """_sidebar_html() is called from literally every route in this file --
    making it degrade instead of propagating StorageMisconfiguredError
    closes this gap at the one call site nearly every route shares."""
    client.put("/pages/hello.md", json={"content": "hi\n"})

    def _raise(self):
        raise StorageMisconfiguredError

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", _raise)

    resp = client.get("/wiki/hello.md/edit")  # edit_page_view's success path calls _sidebar_html
    assert resp.status_code == 200
    assert "Unable to load the page list." in resp.text


def test_view_page_storage_misconfigured_after_initial_read_renders_html_not_json(client, monkeypatch):
    """view_page()'s own list_page_paths()/get_backlinks() calls, made
    AFTER its initial storage.read_page(path) already succeeded, were the
    other gap: read_page() itself never calls list_page_paths(), so
    monkeypatching just that method in isolation cleanly simulates
    "WIKI_ROOT went bad strictly after the first call succeeded" without
    needing to break the read_page() call this route depends on first."""
    client.put("/pages/hello.md", json={"content": "hi\n"})

    def _raise(self):
        raise StorageMisconfiguredError

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", _raise)

    resp = client.get("/wiki/hello.md")
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


def test_tag_view_storage_misconfigured_mid_scan_renders_html_not_json(client, monkeypatch):
    """Regression test for a confirmed major round-14 audit finding (found
    independently by two dimensions): tag_view()'s per-page scan loop
    caught StorageMisconfiguredError nowhere -- it fell through the loop's
    (PageNotFoundError, InvalidPagePathError, PageEncodingError,
    StorageAccessError) tuple straight to the app-wide raw-JSON handler,
    breaking the 'HTML shell, not raw JSON' invariant every other
    StorageMisconfiguredError case in this file already honors. Simulates
    WIKI_ROOT going bad strictly mid-scan (after list_page_paths()
    already succeeded and the first page in the loop was already read)."""
    client.put("/pages/a.md", json={"content": "#tagged\n"})
    client.put("/pages/b.md", json={"content": "#tagged\n"})

    call_count = 0
    real_read_page = LocalFileStorage.read_page

    def _raise_on_second_call(self, path):
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise StorageMisconfiguredError
        return real_read_page(self, path)

    monkeypatch.setattr(LocalFileStorage, "read_page", _raise_on_second_call)

    resp = client.get("/tags/tagged")
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


# -- StorageAccessError extended to every call site StorageMisconfiguredError
# already covers above (round-19 audit) ------------------------------------
# Regression tests for a confirmed major round-19 audit finding: several call
# sites in this file caught StorageMisconfiguredError (rounds 10/13/14) but
# were never extended to also catch StorageAccessError once list_page_paths()
# itself started raising it (round 18) for a single page's permission/OS
# error mid-scan, not just from a fully-broken root -- _sidebar_html (called
# from nearly every route), list_pages_view, view_page's post-read block,
# tag_view's initial scan, recent_changes_view, and graph_view all leaked the
# app-wide raw-JSON 500 instead of the styled error_page()/degraded-sidebar
# HTML every sibling StorageMisconfiguredError case here already gets.


def test_sidebar_html_degrades_gracefully_when_storage_raises_access_error(client, monkeypatch):
    """Same fix and reasoning as this file's identical StorageMisconfiguredError
    test above, extended to StorageAccessError."""
    client.put("/pages/hello.md", json={"content": "hi\n"})

    def _raise(self):
        raise StorageAccessError("hello.md")

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", _raise)

    resp = client.get("/wiki/hello.md/edit")  # edit_page_view's success path calls _sidebar_html
    assert resp.status_code == 200
    assert "Unable to load the page list." in resp.text


def test_list_pages_view_storage_access_error_renders_html_not_json(client, monkeypatch):
    """list_pages_view()'s own storage.list_pages() call -- the first, and
    only, storage call in that route -- never caught StorageAccessError."""
    client.put("/pages/hello.md", json={"content": "hi\n"})

    def _raise(self):
        raise StorageAccessError("hello.md")

    monkeypatch.setattr(LocalFileStorage, "list_pages", _raise)

    resp = client.get("/wiki")
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


def test_view_page_storage_access_error_after_initial_read_renders_html_not_json(client, monkeypatch):
    """Same fix and reasoning as this file's identical StorageMisconfiguredError
    test above (view_page()'s list_page_paths()/get_backlinks() calls, made
    AFTER its initial storage.read_page(path) already succeeded), extended
    to StorageAccessError."""
    client.put("/pages/hello.md", json={"content": "hi\n"})

    def _raise(self):
        raise StorageAccessError("hello.md")

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", _raise)

    resp = client.get("/wiki/hello.md")
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


def test_tag_view_storage_access_error_on_initial_scan_renders_html_not_json(client, monkeypatch):
    """tag_view()'s own initial storage.list_page_paths() call -- distinct
    from the per-page except tuple in its scan loop below, which already
    caught StorageAccessError since round 12 -- never caught it either."""
    client.put("/pages/hello.md", json={"content": "#tagged\n"})

    def _raise(self):
        raise StorageAccessError("hello.md")

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", _raise)

    resp = client.get("/tags/tagged")
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


def test_recent_changes_view_storage_access_error_renders_html_not_json(client, monkeypatch):
    client.put("/pages/hello.md", json={"content": "hi\n"})

    def _raise(self, limit=None):
        raise StorageAccessError("hello.md")

    monkeypatch.setattr(LocalFileStorage, "get_recent_changes", _raise)

    resp = client.get("/recent-changes-page")
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


def test_graph_view_storage_access_error_renders_html_not_json(client, monkeypatch):
    client.put("/pages/hello.md", json={"content": "hi\n"})

    def _raise(self):
        raise StorageAccessError("hello.md")

    monkeypatch.setattr(LocalFileStorage, "get_link_graph", _raise)

    resp = client.get("/graph-page")
    assert resp.status_code == 500
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text


# -- regression tests for round-20 audit findings -------------------------


def test_tag_view_nfc_normalizes_the_incoming_url_tag_before_matching(client):
    """Regression test for a confirmed minor round-20 audit finding:
    tag_view() compared the raw URL `tag` path parameter against
    markup.extract_tags()'s output with no Unicode normalization -- once
    extract_tags() itself started NFC-normalizing every tag it returns
    (this round's own sibling fix), a URL built from one page's tag in a
    DIFFERENT Unicode composition (e.g. an NFD-decomposed href copied out
    of a differently-composed page) would otherwise never match."""
    nfc = unicodedata.normalize("NFC", "카페")
    nfd = unicodedata.normalize("NFD", "카페")
    assert nfc != nfd  # sanity

    client.put("/pages/hello.md", json={"content": f"#{nfc} body\n"})

    resp = client.get(f"/tags/{quote(nfd)}")
    assert resp.status_code == 200
    # _page_list_html, not a bare `in resp.text` -- the every-screen sidebar
    # lists hello.md whether or not the tag matched, and an unmatched tag
    # answers 200 with the empty state, so the bare check held even with the
    # normalization deleted (found auditing this in round 47).
    assert ">hello<" in _page_list_html(resp.text)


def test_history_view_diff_page_not_found_race_renders_html_not_json(client, monkeypatch, tmp_path):
    """Regression test for a confirmed major round-20 audit finding:
    history_view() calls storage.get_history(path) first (caught by the
    route's own top-level try/except), then -- when ?a=/?b= are both
    given -- a SECOND, separate storage.diff_versions(path, a, b) call,
    with no lock held across the two. diff_versions() independently
    re-checks the page's .srcs history and raises PageNotFoundError if
    it's gone by then -- previously missing from this sub-section's own
    except tuple (unlike version_view()'s near-identical, already-fixed
    case), so it fell through to the app-wide JSON handler instead of
    degrading in place like every sibling failure mode here already does.
    Forced deterministically (not timing-dependent): get_history() is
    monkeypatched to delete the underlying .srcs file itself, right after
    computing its own real result, immediately before diff_versions() (a
    few lines later in the same request) ever runs."""
    client.put("/pages/race2.md", json={"content": "v1\n"})
    client.put("/pages/race2.md", json={"content": "v2\n"})

    real_get_history = LocalFileStorage.get_history

    def get_history_then_remove_history_file(self, path, limit=None):
        entries = real_get_history(self, path, limit=limit)
        (tmp_path / "wiki" / ".srcs" / "race2.md.srcs").unlink()
        return entries

    monkeypatch.setattr(LocalFileStorage, "get_history", get_history_then_remove_history_file)

    resp = client.get("/wiki/race2.md/history", params={"a": "1.0", "b": "1.1"})

    assert resp.status_code == 200  # the history page itself is still valid; only the diff sub-section fails
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text
    assert "Page not found" in resp.text


# -- regression tests for round-21 audit findings -------------------------


def test_graph_view_focus_param_nfc_normalizes_before_matching(client):
    """Regression test for a confirmed major round-21 audit finding:
    graph_view() compared the raw `?focus=` query value against
    graph.nodes/graph.unresolved with plain string equality -- a
    different (but visually identical) Unicode composition than what's
    actually stored/returned silently failed to match, resetting `focus`
    to None and falling back to the full-wiki graph instead of the
    requested local one, with no error and `focus=` still visibly present
    in the URL."""
    nfc = unicodedata.normalize("NFC", "café.md")
    nfd = unicodedata.normalize("NFD", "café.md")
    assert nfc != nfd  # sanity

    client.put(f"/pages/{nfc}", json={"content": "hi\n"})

    resp = client.get(f"/graph-page?focus={quote(nfd)}")
    assert resp.status_code == 200
    assert "graph-focus-banner" in resp.text


def test_sidebar_active_highlight_nfc_normalizes_current_path(client, tmp_path: Path):
    """Regression test for a confirmed minor round-21 audit finding:
    _render_sidebar_tree()'s `active` class used a raw `==` between the
    canonical, as-stored page path and the raw route parameter straight
    from the incoming request URL -- on a normalization-folding
    filesystem (this project's own macOS/APFS dev target), read_page()
    can succeed via the filesystem's own folding lookup for a
    differently-composed URL, but the sidebar's active-page highlight
    silently failed to attach to that same page's own nav entry."""
    nfc = unicodedata.normalize("NFC", "café.md")
    nfd = unicodedata.normalize("NFD", "café.md")
    assert nfc != nfd  # sanity

    client.put(f"/pages/{nfc}", json={"content": "hi\n"})
    if not (tmp_path / "wiki" / nfd).exists():
        pytest.skip("this filesystem keeps Unicode compositions apart, so the NFD address names no page here")

    resp = client.get(f"/wiki/{quote(nfd)}")
    assert resp.status_code == 200
    assert 'class="active"' in resp.text


# -- regression tests for round-47 audit findings -------------------------
# Round 21's two tests above fixed the NFD-URL/NFC-on-disk direction by
# normalizing the incoming value. The other direction -- an NFD-composed
# name ON DISK -- was left open: list_page_paths() returns
# `fs_path.relative_to(root)` verbatim (no Unicode normalization anywhere in
# storage/local.py), so folding only the query side moved the mismatch
# instead of closing it. Both of these write the NFD spelling and then use
# the app's OWN links for it.


def test_sidebar_active_highlight_matches_a_page_stored_under_an_nfd_name(client):
    nfc = unicodedata.normalize("NFC", "café.md")
    nfd = unicodedata.normalize("NFD", "café.md")
    assert nfc != nfd  # sanity

    client.put(f"/pages/{quote(nfd)}", json={"content": "hi\n"})
    # The filesystems this project targets (APFS, ext4) preserve the
    # composition they are given; if that ever stops holding, this is the
    # assertion that says so rather than the ones below failing obscurely.
    assert f'href="{page_url(nfd)}"' in client.get("/wiki").text

    resp = client.get(f"/wiki/{quote(nfd)}")
    assert resp.status_code == 200
    sidebar = resp.text.split('class="sidebar" aria-label="Pages">', 1)[1].split("</nav>", 1)[0]
    assert f'<a class="active" aria-current="page" href="{page_url(nfd)}">' in sidebar


def test_graph_view_focus_matches_a_page_stored_under_an_nfd_name(client):
    nfc = unicodedata.normalize("NFC", "café.md")
    nfd = unicodedata.normalize("NFD", "café.md")
    assert nfc != nfd  # sanity

    client.put(f"/pages/{quote(nfd)}", json={"content": "hi\n"})
    client.put("/pages/other.md", json={"content": "hi\n"})

    # Exactly the link view_page() renders for this page, built from the
    # as-stored (NFD) path -- so this is reachable straight from the UI.
    resp = client.get(f"/graph-page?focus={quote(nfd)}")
    assert resp.status_code == 200
    # The "Local graph around X" banner itself, not just the class name.
    # `graph-focus-banner` used to appear in the inlined stylesheet too, so
    # the bare class check held for the unscoped full graph as well; the
    # sheet is linked rather than inlined since round 56, and the banner
    # text is still the thing this test is about.
    assert f"<strong>{markup.page_name(nfd)}</strong>" in resp.text
    # ...and the same as-stored spelling reached the client script, rather
    # than the page silently rendering the whole wiki with `focus=` still
    # visible in the URL.
    assert json.dumps(nfd) in resp.text


# -- regression tests for round-22 audit findings -------------------------


def test_view_page_via_symlink_alias_uses_canonical_path_for_local_graph_and_active_highlight(
    client,
    tmp_path: Path,
):
    """Regression test for a confirmed major round-22 audit finding:
    view_page() built its "Local graph" link and the sidebar's
    `current_path` from the raw, un-canonicalized URL `path` parameter,
    not `page.path` (the RESOLVED/canonical path storage.read_page()
    already returns per round 21's symlink-canonicalization fix). Viewing
    a page through an ordinary, non-escaping internal symlink alias (e.g.
    root/mirror.md -> root/notes/foo.md) rendered successfully, but the
    "Local graph" link used the alias name -- which graph_view()'s
    `focus` can never match (list_page_paths() never lists an internal
    alias, only its canonical target, per round 21's own companion fix)
    -- silently falling back to the full, unscoped wiki graph. The
    sidebar's active-highlight failed for the identical reason."""
    client.put("/pages/notes/foo.md", json={"content": "# Foo\n\nHello [[Bar]]\n"})
    client.put("/pages/bar.md", json={"content": "bar page\n"})

    root = tmp_path / "wiki"
    (root / "mirror.md").symlink_to(root / "notes" / "foo.md")

    resp = client.get("/wiki/mirror.md")
    assert resp.status_code == 200
    assert 'class="active"' in resp.text

    m = re.search(r'href="(/graph-page\?focus=[^"]*)"', resp.text)
    assert m is not None, "no 'Local graph' link found"
    assert m.group(1) == "/graph-page?focus=notes/foo.md"

    graph_resp = client.get(m.group(1))
    assert graph_resp.status_code == 200
    assert "graph-focus-banner" in graph_resp.text


def test_edit_history_and_version_views_via_symlink_alias_also_show_active_highlight(
    client,
    tmp_path: Path,
):
    """Regression test for a confirmed major round-23 audit finding:
    round 22's `path = page.path` canonicalization fix (see
    test_view_page_via_symlink_alias_uses_canonical_path_for_local_graph_and_active_highlight
    above) was scoped to view_page() only -- edit_page_view(), history_view(),
    and version_view() all take the identical `{path:path}` URL parameter,
    can be reached through the identical symlink alias, and each still
    built `_sidebar_html(storage, path)` from the raw, un-canonicalized
    alias, so the sidebar's active-highlight silently failed on all three
    screens while correctly showing on view_page() for the very same
    page."""
    client.put("/pages/notes/foo.md", json={"content": "# Foo\n\nHello\n"})

    root = tmp_path / "wiki"
    (root / "mirror.md").symlink_to(root / "notes" / "foo.md")

    for suffix in ("/edit", "/history", "/versions/1.0"):
        resp = client.get(f"/wiki/mirror.md{suffix}")
        assert resp.status_code == 200, suffix
        assert 'class="active"' in resp.text, f"{suffix}: sidebar active-highlight missing"


def test_version_view_has_a_document_heading(client):
    """Regression test for a confirmed major round-24 audit finding:
    version_view()'s body was built from _doc_header() (a <div>/<span>,
    not a heading), a <p class="meta">, and a raw, NEVER-markdown-rendered
    <pre> showing the historical content verbatim -- so even a version
    whose content starts with "# Title" stayed literal, escaped text, not
    an <h1>. No <hN> was emitted anywhere, unlike every other route in
    this file -- a screen-reader user navigating by heading (the standard
    SR page-orientation technique) found nothing identifying the page,
    deterministically, regardless of the version's actual content."""
    client.put("/pages/hello.md", json={"content": "# Title\n\nbody v1\n"})
    client.put("/pages/hello.md", json={"content": "# Title\n\nbody v2\n"})

    resp = client.get("/wiki/hello.md/versions/1.0")
    assert resp.status_code == 200
    assert "<h1" in resp.text


def test_view_page_gets_a_fallback_heading_when_the_page_has_none_of_its_own(client):
    """Regression test for a confirmed minor round-24 audit finding:
    view_page()'s success-path body was just _doc_header() (a <div>/
    <span>, not a heading) followed by the page's own rendered markdown --
    so the document had an <h1> only if the page's own content happened to
    start with a "# Heading" line. An ordinary, unremarkable page that's
    just paragraphs/lists left the ENTIRE rendered document, chrome
    included, with zero heading elements at all."""
    client.put("/pages/hello.md", json={"content": "Just a plain paragraph with no heading at all.\n\nAnother one.\n"})

    resp = client.get("/wiki/hello.md")
    assert resp.status_code == 200
    assert "<h1" in resp.text


def test_view_page_does_not_double_up_the_heading_when_the_page_has_its_own(client):
    """Regression guard for the fix above: a page whose markdown DOES
    start with a real "# Title" heading must still get exactly ONE <h1>
    -- the fallback must not stack a second, redundant heading on top of
    the page's own real one (which would itself be a fresh accessibility
    regression: more than one <h1> per document defeats the "one
    top-level landmark" convention screen readers rely on)."""
    client.put("/pages/hello.md", json={"content": "# Real Title\n\nbody\n"})

    resp = client.get("/wiki/hello.md")
    assert resp.status_code == 200
    assert resp.text.count("<h1") == 1


def test_view_page_still_gets_a_fallback_heading_when_the_only_h1_is_nested_in_a_blockquote(client):
    # Regression test for a confirmed MEDIUM round-38 audit finding: the
    # round-24 fallback above used to check for a literal "<h1" substring
    # anywhere in the rendered article -- but a level-1 heading nested
    # inside a blockquote (e.g. "> # Nested Title") ALSO renders as a real
    # <h1 id="...">, via render.py's own heading-id hook, even though it
    # isn't the page's own title. A page with no top-level heading of its
    # own, but containing such a nested one, ended up with the fallback
    # wrongly suppressed -- reintroducing the exact "no heading identifies
    # this page" accessibility failure the round-24 fix was written to
    # close, just for this one content shape.
    content = "Some intro with no heading of its own.\n\n> # Nested Title Inside A Blockquote\n> more quoted text\n"
    client.put("/pages/noh1.md", json={"content": content})

    resp = client.get("/wiki/noh1.md")
    assert resp.status_code == 200
    article_start = resp.text.index('<article id="page-content">')
    before_article = resp.text[: resp.text.index("<h1")]
    assert "<h1>noh1</h1>" in resp.text[len(before_article) : article_start]
    # And the nested heading itself must still render normally, untouched.
    assert '<h1 id="nested-title-inside-a-blockquote">' in resp.text


def test_view_page_still_gets_a_fallback_heading_when_the_only_h1_is_nested_in_a_callout(client):
    # Companion to the test above: the identical failure for a heading
    # nested inside a callout body (callout.py's own blockquote-based
    # feature -- see _ContainerAwareH1Finder's own docstring for why this
    # needs a real element stack, not just blockquote-awareness, since a
    # callout renders as <div class="callout ...">, not <blockquote>).
    content = "intro with no heading of its own\n\n> [!note]\n> # Heading inside a callout\n"
    client.put("/pages/callout_h1.md", json={"content": content})

    resp = client.get("/wiki/callout_h1.md")
    assert resp.status_code == 200
    article_start = resp.text.index('<article id="page-content">')
    before_article = resp.text[: resp.text.index("<h1")]
    assert "<h1>callout_h1</h1>" in resp.text[len(before_article) : article_start]


def test_view_page_a_top_level_h1_after_a_closed_blockquote_still_suppresses_the_fallback(client):
    # Regression guard for _ContainerAwareH1Finder's own "real stack, not
    # a flat flag" design point: a blockquote that closes BEFORE a later,
    # genuinely top-level "# Title" must not make that later heading look
    # like it's still "inside" the earlier, already-closed blockquote.
    content = "> a quote with no heading in it\n\n# A Real Top-Level Title\n\nbody\n"
    client.put("/pages/quote_then_h1.md", json={"content": content})

    resp = client.get("/wiki/quote_then_h1.md")
    assert resp.status_code == 200
    assert "quote_then_h1.md</h1>" not in resp.text  # fallback correctly suppressed
    assert resp.text.count("<h1") == 1


def test_view_page_a_math_div_inside_a_callout_does_not_desync_the_container_stack(client):
    # Regression guard for _ContainerAwareH1Finder's own "push/pop every
    # tag, not just blockquote/div/details" design point: render.py emits
    # <div class="math">...</div> for a math block, which is NOT a
    # container this scanner cares about -- if closing it were naively
    # treated as "any </div> decrements container depth", a math div
    # closing while STILL genuinely inside a real callout would
    # prematurely pop the callout's own container state, letting content
    # still inside the callout wrongly look "top-level".
    content = "intro with no heading of its own\n\n> [!note]\n> $$x^2$$\n> # Heading still inside the callout\n"
    client.put("/pages/math_in_callout.md", json={"content": content})

    resp = client.get("/wiki/math_in_callout.md")
    assert resp.status_code == 200
    article_start = resp.text.index('<article id="page-content">')
    before_article = resp.text[: resp.text.index("<h1")]
    assert "<h1>math_in_callout</h1>" in resp.text[len(before_article) : article_start]


def test_view_page_still_gets_a_fallback_heading_when_the_only_h1_is_nested_in_a_bullet_list_item(client):
    # Regression test for a confirmed MEDIUM round-40 audit finding:
    # _ContainerAwareH1Finder._is_container() only classified blockquote/
    # callout wrappers as containers (rounds 24/38's fix scope) -- but
    # mistune legally renders an ATX heading as the first block of a
    # bullet list item ("- # Title" -> "<li><h1 id=...>Title</h1></li>"),
    # a fairly natural way to draft a quick note or accidental
    # un-intended markdown from a mis-indented "- # foo" line. A page
    # whose only heading is written this way ended up with NO real
    # top-level, page-identifying heading anywhere in the rendered
    # document, reintroducing the exact round-24 accessibility failure
    # for list-nested headings specifically.
    client.put("/pages/listheading.md", json={"content": "- # Nested Heading\n\nSome text after.\n"})

    resp = client.get("/wiki/listheading.md")
    assert resp.status_code == 200
    article_start = resp.text.index('<article id="page-content">')
    before_article = resp.text[: resp.text.index("<h1")]
    assert "<h1>listheading</h1>" in resp.text[len(before_article) : article_start]
    # And the list-nested heading itself must still render normally.
    assert '<h1 id="nested-heading">Nested Heading</h1>' in resp.text


def test_view_page_still_gets_a_fallback_heading_when_the_only_h1_is_nested_in_an_ordered_list_item(client):
    # Companion to the test above: the identical failure for an ORDERED
    # list item, not just a bullet one.
    client.put("/pages/orderedlistheading.md", json={"content": "1. # Ordered nested heading\n\nbody\n"})

    resp = client.get("/wiki/orderedlistheading.md")
    assert resp.status_code == 200
    article_start = resp.text.index('<article id="page-content">')
    before_article = resp.text[: resp.text.index("<h1")]
    assert "<h1>orderedlistheading</h1>" in resp.text[len(before_article) : article_start]


def test_view_page_still_gets_a_fallback_heading_when_the_only_h1_came_from_a_transclusion(client):
    # Regression test for a confirmed MEDIUM round-47 audit finding:
    # _ContainerAwareH1Finder._is_container() classified blockquote/
    # callout/list wrappers as containers but not `<div class="wiki-embed">`
    # -- render.py's wrapper for a whole-line `![[Note]]` transclusion. A
    # host page with no heading of its own that transcludes a page which
    # HAS one therefore suppressed its own fallback, and the only <h1> in
    # the document was the title of a DIFFERENT page: a screen-reader user
    # navigating by heading was told they were on "Inner Title" while
    # viewing host.md.
    client.put("/pages/inner.md", json={"content": "# Inner Title\n\ninner body\n"})
    client.put("/pages/host.md", json={"content": "Some intro prose.\n\n![[inner]]\n"})

    resp = client.get("/wiki/host.md")
    assert resp.status_code == 200
    assert '<div class="wiki-embed">' in resp.text  # the transclusion really happened
    article_start = resp.text.index('<article id="page-content">')
    before_article = resp.text[: resp.text.index("<h1")]
    assert "<h1>host</h1>" in resp.text[len(before_article) : article_start]
    # And the transcluded page's own heading must still render normally.
    assert "Inner Title" in _page_content(resp.text)


# -- accessibility fixes (round-6 audit) --------------------------------------


def test_page_shell_has_lang_attribute(client):
    resp = client.get("/wiki")
    assert '<html lang="en">' in resp.text


def test_page_shell_has_skip_link_and_main_landmark(client):
    resp = client.get("/wiki")
    assert '<a class="skip-link" href="#main-content">Skip to content</a>' in resp.text
    assert '<main id="main-content" class="content-group" tabindex="-1">' in resp.text


def test_page_shell_nav_landmarks_have_distinct_aria_labels(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/wiki")
    assert '<nav class="site-nav" aria-label="Site">' in resp.text
    assert '<nav class="sidebar" aria-label="Pages">' in resp.text


def test_edit_page_textarea_and_message_input_have_labels(client):
    resp = client.get("/wiki/hello.md/edit")
    assert '<label class="sr-only" for="wiki-editor">Page content</label>' in resp.text
    assert '<label class="sr-only" for="wiki-message">Edit summary</label>' in resp.text


def test_wiki_edit_view_offers_a_visible_author_field_beside_save(client):
    """Round 56. The browser editor was the only write surface in this app
    that never asked who was writing: `edit_save.js` sent Content-Type and
    the If-Match family and nothing else, so `get_author()`'s fallback made
    every human edit made through this screen "anonymous", while MCP has
    always REQUIRED an author on the argument that `.srcs` history cannot be
    amended afterwards.

    The field has to be VISIBLE and editable, not a value the browser
    remembers and stamps on by itself -- SPEC §4.5/§9.5 refuse to attribute
    an edit to someone who may not have made it, which is why a capture
    commit is authored `(external edit)` rather than by whoever pressed
    save. So this asserts the field is in the toolbar the author is looking
    at when they save, and that it is a real text input rather than a hidden
    one.

    The CSS half is the other side of that: an `#wiki-author` id selector
    outscores `.wiki-toolbar input[type="text"]`, and
    `test_form_control_borders_clear_wcag_non_text_contrast_in_both_themes`
    reads only that shared rule's body -- so a border/background/color
    declared here would quietly take this field out of the contrast guard's
    reach without failing it. Width declarations cannot do that.
    """
    from moziwiki.templating import _CSS  # noqa: PLC0415

    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/wiki/hello.md/edit")
    toolbar = resp.text.split('<div class="wiki-toolbar">', 1)[1].split("</div>", 1)[0]

    assert '<label class="sr-only" for="wiki-author">' in toolbar, toolbar
    assert '<input id="wiki-author"' in toolbar, toolbar
    field = toolbar.split('<input id="wiki-author"', 1)[1].split(">", 1)[0]
    assert 'type="text"' in field, field
    assert "hidden" not in field, field
    # Beside Save, on the same strip, so it is in front of whoever is about
    # to write -- not parked somewhere else on the page.
    assert ">Save<" in toolbar, toolbar
    assert toolbar.index('<input id="wiki-author"') < toolbar.index(">Save<")

    rule = _CSS.split("#wiki-author {", 1)[1].split("}", 1)[0]
    declared = {d.split(":", 1)[0].strip() for d in rule.split(";") if d.strip()}
    assert declared <= {"flex", "flex-basis", "flex-grow", "flex-shrink", "width", "min-width", "max-width"}, declared


def test_wiki_editor_sends_the_author_it_shows_and_nothing_else(client):
    """The remembered name prefills the FIELD; only the field reaches the wire.

    That distinction is the whole design (see edit_page.html's comment on the
    input): a name silently attached to a request from storage would sign the
    previous person's name to a stranger's edit on a shared browser, which is
    the mistake SPEC §4.5 already refuses to make one layer down. So the
    header's value must trace to the input the author can see and change, and
    the line that builds it must not read `localStorage` -- while
    `restoreWikiAuthor()`, whose whole job IS to read it, must put it back
    into the field.

    Read off the response the editor actually ships, so this fails if the
    template and the script drift apart.
    """
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/wiki/hello.md/edit")

    body = resp.text.split("async function saveWikiPage()", 1)[1].split("\n}\n", 1)[0]
    reads = [ln for ln in body.splitlines() if "document.getElementById('wiki-author')" in ln]
    assert reads, body
    match = re.search(r"const (\w+) = document\.getElementById\('wiki-author'\)", reads[0])
    assert match, reads
    from_field = match.group(1)

    header_lines = [ln for ln in body.splitlines() if "X-Wiki-Author" in ln]
    assert header_lines, body
    for line in header_lines:
        assert from_field in line, line
        assert "localStorage" not in line, line

    # And it goes out ENCODED, never assigned straight through. A header
    # value is a ByteString, so a name above U+00FF makes `fetch` throw
    # "String contains non ISO-8859-1 code point" before the request leaves
    # -- which for a Korean team is the ordinary case, not an edge one. So
    # whatever the header line calls on the field's value has to be
    # something that turns the name into bytes.
    called = re.search(rf"=\s*(\w+)\(\s*{from_field}\s*\)", header_lines[0])
    assert called, header_lines[0]
    encoder_body = resp.text.split(f"function {called.group(1)}(", 1)[1].split("\n}\n", 1)[0]
    assert "TextEncoder" in encoder_body, encoder_body
    # Inside the save path, the remembered key is only ever WRITTEN. If it is
    # ever read here, something is putting a stored name on a request.
    for line in body.splitlines():
        if "WIKI_AUTHOR_KEY" in line:
            assert "setItem" in line, line

    restore_body = resp.text.split("function restoreWikiAuthor()", 1)[1].split("\n}\n", 1)[0]
    assert "localStorage" in restore_body, restore_body
    assert "wiki-author" in restore_body, restore_body


def test_an_empty_author_field_still_saves_and_is_recorded_as_anonymous(client):
    """Blank is a legitimate answer, and `get_author()` stays its only definer.

    Both shapes the editor can produce: no header at all (the field was left
    empty, so `edit_save.js` omits it), and a present-but-empty one (what a
    client that sent it unconditionally would do). Neither is a validation
    failure and both land on the same word.
    """
    created = client.put("/pages/hello.md", json={"content": "hi\n"})
    assert created.status_code == 201
    assert created.json()["author"] == "anonymous"

    # If-Match because an overwrite requires one (428 otherwise) -- the same
    # conditional write edit_save.js already sends.
    headers = [
        (b"x-wiki-author", b""),
        (b"content-type", b"application/json"),
        (b"if-match", f'"{created.json()["version"]}"'.encode()),
    ]
    again = client.put("/pages/hello.md", headers=headers, json={"content": "hi again\n"})
    assert again.status_code == 200
    assert again.json()["author"] == "anonymous"
    assert client.get("/pages/hello.md").json()["author"] == "anonymous"


def test_a_non_ascii_author_survives_the_encoding_the_editor_has_to_use(client):
    """Pins the server half `authorHeaderValue()` depends on.

    A header value is a ByteString, so a browser refuses to construct
    `{'X-Wiki-Author': '홍길동'}` at all -- "String contains non ISO-8859-1
    code point", thrown before any request leaves. The editor therefore sends
    the name's UTF-8 BYTES, one per code unit, which is byte-identical to what
    `curl -H` already sends and what `dependencies._fix_latin1_mojibake()`
    already recovers. This drives that exact byte sequence, for the names this
    deployment actually has.

    Raw (bytes, bytes) header tuples, like
    test_author_header_with_non_ascii_utf8_bytes_is_not_mojibake_corrupted in
    tests/test_pages.py, to reproduce the wire rather than httpx's own
    str-encoding rules.

    This passes without the client-side patch, deliberately: it is the
    contract the patch relies on, not a guard on the patch.
    """
    for i, name in enumerate(("mingi", "홍길동", "José", "김민기 (기획)")):
        encoded = "".join(chr(b) for b in name.encode("utf-8"))
        assert all(ord(ch) <= 0xFF for ch in encoded), name
        headers = [(b"x-wiki-author", encoded.encode("latin-1")), (b"content-type", b"application/json")]
        resp = client.put(f"/pages/author-{i}.md", headers=headers, json={"content": "hi\n"})
        assert resp.status_code == 201, resp.text
        assert resp.json()["author"] == name
        # Durably persisted, not just echoed back from the request.
        assert client.get(f"/pages/author-{i}.md").json()["author"] == name


def test_graph_page_search_input_has_label(client):
    resp = client.get("/graph-page")
    assert '<label class="sr-only" for="graph-search">Filter graph nodes by name</label>' in resp.text


def test_graph_page_depth_control_has_aria_live_region(client):
    resp = client.get("/graph-page")
    assert 'role="status" aria-live="polite" aria-labelledby="graph-depth-label"' in resp.text


def _save(client, path, content):
    exists = client.get(f"/pages/{path}").status_code == 200
    client.put(f"/pages/{path}", json={"content": content}, headers={"If-Match": "*"} if exists else {})


def _checked(html):
    return dict(re.findall(r'<input type="radio" name="(.)" value="([^"]+)"[^>]* checked>', html))


def test_history_compares_two_versions_picked_with_radio_buttons(client):
    for n in range(4):
        _save(client, "hello.md", f"text {n}\n")
    history = client.get("/wiki/hello/history").text
    assert 'aria-label="Compare from v1.0"' in history and 'aria-label="Compare to v1.0"' in history
    assert '<input name="a"' not in history
    assert _checked(history) == {"a": "1.2", "b": "1.3"}

    compared = client.get("/wiki/hello/history?a=1.0&b=1.2").text
    assert '<h2 id="diff">Diff v1.0 → v1.2</h2>' in compared
    assert _checked(compared) == {"a": "1.0", "b": "1.2"}


def test_a_version_cannot_be_picked_against_itself():
    # The rule lives in the stylesheet and names the two fields of the form.
    for picked, other in (("a", "b"), ("b", "a")):
        assert f'.delta-actions:has(input[name="{picked}"]:checked) input[name="{other}"]' in templating._CSS


def test_history_of_one_version_has_nothing_to_compare(client):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    history = client.get("/wiki/hello/history").text
    assert 'type="radio"' not in history and "Compare" not in history


def test_history_shows_twenty_versions_and_then_more(client):
    for n in range(45):
        _save(client, "hello.md", f"text {n}\n")

    def rows(query=""):
        html = client.get(f"/wiki/hello/history{query}").text
        return html.count('class="delta-node"'), html

    shown, html = rows()
    assert shown == 20
    # A button of the form, so the versions picked so far go along with it.
    assert 'name="count" value="40" formaction="/wiki/hello/history#r20">Show more (25 older)</button>' in html
    shown, html = rows("?a=1.20&b=1.40&count=40")
    assert shown == 40 and "Show more (5 older)" in html
    assert _checked(html) == {"a": "1.20", "b": "1.40"}
    # Comparing from the longer list has to come back to it.
    assert html.count('<button type="submit" name="count" value="40">Compare</button>') == 2
    shown, html = rows("?count=60")
    assert shown == 45 and "Show more" not in html
    for odd in ("", "x", "-1", "0", "9" * 5000):
        assert rows(f"?count={odd}")[0] == 20, odd


@pytest.mark.parametrize("url", ["/wiki/hello", "/wiki", "/recent-changes-page"])
def test_a_version_badge_leads_to_the_history(client, url):
    client.put("/pages/hello.md", json={"content": "hi\n"})
    link = r'<a class="history-link" href="/wiki/hello/history"[^>]*><span class="version-badge'
    assert re.search(link, client.get(url).text)


def test_an_old_version_is_shown_as_the_page_it_was(client):
    client.put("/pages/hello.md", json={"content": "# Old title\n\n**bold** then\n"})
    _save(client, "hello.md", "# New title\n")
    history = client.get("/wiki/hello/history").text
    assert 'href="/wiki/hello?action=recall&amp;rev=1.0">view</a>' in history
    assert 'href="/wiki/hello?action=raw&amp;rev=1.0">source</a>' in history

    old = client.get("/wiki/hello?action=recall&rev=1.0").text
    assert "<strong>bold</strong> then" in old and "New title" not in old

    assert "**bold** then" in client.get("/wiki/hello?action=raw&rev=1.0").text
    assert "\n# New title\n</pre>" in client.get("/wiki/hello?action=raw").text


@pytest.mark.parametrize("action", ["recall", "raw"])
def test_only_an_old_version_carries_a_notice(client, action):
    client.put("/pages/hello.md", json={"content": "one\n"})
    _save(client, "hello.md", "two\n")

    old = client.get(f"/wiki/hello?action={action}&rev=1.0").text
    assert "You are viewing an old version, v1.0." in old
    assert '<a href="/wiki/hello">View the current page</a>' in old
    assert '<span class="version-badge">v1.0</span>' in old
    # The current version, by its own address or by its number, is just the page.
    for url in ("/wiki/hello", f"/wiki/hello?action={action}", f"/wiki/hello?action={action}&rev=1.1"):
        current = client.get(url).text
        assert "old version" not in current, url
        assert '<span class="version-badge head">v1.1</span>' in current, url


@pytest.mark.parametrize("action", ["recall", "raw"])
def test_the_last_recorded_version_is_old_once_the_file_was_changed_outside(client, tmp_path, action):
    client.put("/pages/hello.md", json={"content": "recorded\n"})
    (tmp_path / "wiki" / "hello.md").write_text("changed outside\n", encoding="utf-8")
    recorded = client.get(f"/wiki/hello?action={action}&rev=1.0").text
    assert "You are viewing an old version, v1.0." in recorded
    assert 'href="/wiki/hello/edit?version=1.0"' in recorded


@pytest.mark.parametrize("text", ["no final newline", "two\r\nlines\r\n"])
def test_the_last_recorded_version_is_current_however_the_file_ends_its_lines(client, tmp_path, text):
    (tmp_path / "wiki").mkdir(exist_ok=True)
    (tmp_path / "wiki" / "hello.md").write_bytes(text.encode())
    client.post("/reconcile")
    assert "old version" not in client.get("/wiki/hello?action=recall&rev=1.0").text


def test_the_backlinks_link_without_scripts_stays_on_the_version_shown(client):
    client.put("/pages/hello.md", json={"content": "one\n"})
    _save(client, "hello.md", "two\n")
    link = re.compile(r'<noscript><a href="([^"]+)">Show backlinks</a>')
    assert link.search(client.get("/wiki/hello").text)[1] == "/wiki/hello?backlinks=1#backlinks-panel"
    href = unescape(link.search(client.get("/wiki/hello?action=recall&rev=1.0").text)[1])
    assert href == "/wiki/hello?action=recall&rev=1.0&backlinks=1#backlinks-panel"
    followed = client.get(href).text
    assert "old version, v1.0" in followed and "No backlinks." in followed


def test_an_old_version_of_a_deleted_page_is_still_shown(client):
    client.put("/pages/gone.md", json={"content": "**was here**\n"})
    client.delete("/pages/gone.md", headers={"If-Match": "*"})
    assert client.get("/wiki/gone").status_code == 404
    old = client.get("/wiki/gone?action=recall&rev=1.0").text
    assert "<strong>was here</strong>" in old and "You are viewing an old version" in old


def test_a_version_that_does_not_exist_is_not_the_live_page(client):
    client.put("/pages/hello.md", json={"content": "live content\n"})
    for action in ("recall", "raw"):
        resp = client.get(f"/wiki/hello?action={action}&rev=9.9")
        assert resp.status_code == 404
        assert "live content" not in resp.text


def test_old_version_addresses_lead_to_the_recall_one(client):
    client.put("/pages/한글.md", json={"content": "text\n"})
    old = client.get("/wiki/한글/versions/1.0", follow_redirects=False)
    assert (old.status_code, old.headers["location"]) == (307, f"/wiki/{quote('한글')}?action=recall&rev=1.0")
    with_md = client.get("/wiki/한글.md?action=raw&rev=1.0", follow_redirects=False)
    assert with_md.headers["location"] == f"/wiki/{quote('한글')}?action=raw&rev=1.0"


def test_diff_view_colors_an_added_line_starting_with_plusplus(client):
    # Regression test for a confirmed round-13 audit finding:
    # _render_diff_lines classified a line by checking whether it
    # startswith ("+++", "---") -- but a unified diff's real file headers
    # ("--- Version X"/"+++ Version Y") aren't the only lines that can
    # start with those three characters: an ADDED line whose own content
    # happens to start with "++" (e.g. a C-style `++i`) becomes
    # "+++<rest>" once prefixed with its own single "+" diff marker --
    # indistinguishable from a real header under a prefix check, so it
    # rendered unstyled instead of green. Fixed by classifying the first
    # two lines by POSITION (always the real headers for a non-empty
    # diff) instead of by content prefix.
    client.put("/pages/test.md", json={"content": "hello\nworld\n"})
    client.put("/pages/test.md", json={"content": "hello\n++plusplus content\nworld\n"}, headers={"If-Match": "*"})
    resp = client.get("/wiki/test.md/history?a=1.0&b=1.1")
    assert '<span class="diff-add">+++plusplus content</span>' in resp.text
    # The real headers must still render unstyled, not as diff-add/diff-del.
    assert "<span" not in resp.text.split("--- Version 1.0", 1)[1].split("\n", 1)[0]


def test_diff_view_colors_a_removed_line_starting_with_minusminus(client):
    # Same fix, the symmetric REMOVED-line case ("--" content -> "---<rest>").
    client.put("/pages/test2.md", json={"content": "hello\n--minusminus content\nworld\n"})
    client.put("/pages/test2.md", json={"content": "hello\nworld\n"}, headers={"If-Match": "*"})
    resp = client.get("/wiki/test2.md/history?a=1.0&b=1.1")
    assert '<span class="diff-del">---minusminus content</span>' in resp.text


def test_diff_view_has_no_spurious_blank_line_after_colored_spans(client):
    # Regression test for a confirmed round-15 audit finding: the diff body
    # used to be built as "\n".join(rendered), where colored lines are
    # `display: block` <span>s -- a block-level element already starts its
    # own new line on both sides with no whitespace needed, so the literal
    # "\n" the join() ALSO inserted right after such a span's closing tag
    # was a second, additional line break inside the <pre> (white-space:
    # pre), rendering as its own visible blank row directly under every
    # hunk header and every added/removed line -- i.e. under essentially
    # every line that matters in a diff.
    #
    # Asserted against the REAL rendered response rather than a helper's
    # return value: since the Jinja port, the decision is split across
    # views._diff_pieces() (which flags where a separator belongs) and
    # history.html (which emits it), so only the rendered output actually
    # covers both halves. This content pair produces exactly the diff shape
    # the original unit test used: two plain headers, a hunk header, an
    # unchanged line, a removed line, an added line, another unchanged line.
    client.put("/pages/diffspacing.md", json={"content": "unchanged\nold\nmore\n"})
    client.put("/pages/diffspacing.md", json={"content": "unchanged\nnew\nmore\n"}, headers={"If-Match": "*"})
    resp = client.get("/wiki/diffspacing.md/history?a=1.0&b=1.1")
    assert resp.status_code == 200
    # rsplit, not split. wiki.css's own comment about these tokens quotes the
    # literal string `<pre class="diff-view">`, and that stylesheet used to be
    # inlined into every page's <head> -- so the FIRST occurrence in the
    # response was the CSS comment, not the real element. Round 56 linked the
    # sheet instead, so there is only one occurrence now; rsplit stays because
    # it is correct either way and because the comment it was dodging is still
    # in the file, one `<link>` away.
    html = resp.text.rsplit('<pre class="diff-view">', 1)[1].split("</pre>", 1)[0]
    # No line of output may be empty -- a blank "\n\n" run means a
    # spurious blank row snuck back in. A block-level <span> (the colored
    # lines) needs no surrounding "\n" at all -- its own CSS `display:
    # block` already supplies the line break on both sides (confirmed
    # live in a real browser via DOM row-position measurements) -- so an
    # explicit "\n" is only expected between two PLAIN, non-span lines
    # (here: the two header lines).
    assert "\n\n" not in html, f"spurious blank line(s) in diff output: {html!r}"
    assert html.count("\n") == 1, f"expected exactly one '\\n' (between the two plain headers): {html!r}"


def _wcag_contrast(hex_a: str, hex_b: str) -> float:
    def to_rgb(h):
        h = h.lstrip("#")
        return tuple(int(h[i : i + 2], 16) for i in (0, 2, 4))

    def rel_luminance(rgb):
        def chan(c):
            c = c / 255
            return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

        r, g, b = rgb
        return 0.2126 * chan(r) + 0.7152 * chan(g) + 0.0722 * chan(b)

    l_a = rel_luminance(to_rgb(hex_a)) + 0.05
    l_b = rel_luminance(to_rgb(hex_b)) + 0.05
    return max(l_a, l_b) / min(l_a, l_b)


def test_diff_hunk_text_clears_wcag_aa_contrast_against_its_real_backdrop():
    # Regression test for a confirmed major round-14 audit finding:
    # .diff-hunk rendered var(--ink-dim) directly -- the SAME composited-
    # background bug the --diff-add-text/--diff-del-text tokens (rounds
    # 11/12) already document fixing for .diff-add/.diff-del, just never
    # applied here too. .diff-hunk sits on the identical --bg-raised
    # backdrop (<pre class="diff-view">) -- --ink-dim (#6B7280) vs
    # --bg-raised (#F5F5F5) measures 4.434:1, just under WCAG AA's 4.5:1
    # floor for normal text. Computed against the actual shipped CSS
    # values (extracted from templates._CSS via regex), not hardcoded
    # duplicates that could silently drift from the real tokens.
    from moziwiki.templating import _CSS

    m_light = re.search(r"--diff-hunk-text:\s*(#[0-9A-Fa-f]{6})", _CSS)
    m_bg_raised_light = re.search(r"--bg-raised:\s*(#[0-9A-Fa-f]{6})", _CSS)
    assert m_light and m_bg_raised_light
    contrast = _wcag_contrast(m_light.group(1), m_bg_raised_light.group(1))
    assert contrast >= 4.5, f"--diff-hunk-text vs --bg-raised (light) is only {contrast:.2f}:1"


def test_wikitag_and_wiki_embed_note_clear_wcag_aa_contrast_against_their_real_backdrop():
    # Regression test for a confirmed minor round-21 audit finding:
    # a.wikitag / .wiki-embed-note rendered var(--ink-dim) directly -- the
    # SAME --ink-dim-vs---bg-raised contrast bug --diff-hunk-text's own
    # fix (round 14, see the test right above) already documents for
    # .diff-hunk, just never applied to these two selectors. A GFM table
    # header cell (`th { background: var(--bg-raised); }`, standard
    # markdown, no plugin needed) or a .callout body (also --bg-raised)
    # containing a #tag or an embed of a missing page puts either class
    # directly on that backdrop, at the same failing 4.434:1 ratio.
    from moziwiki.templating import _CSS

    assert "a.wikitag {" in _CSS
    assert "var(--diff-hunk-text)" in _CSS.split("a.wikitag {", 1)[1].split("}", 1)[0]
    assert ".wiki-embed-note {" in _CSS
    assert "var(--diff-hunk-text)" in _CSS.split(".wiki-embed-note {", 1)[1].split("}", 1)[0]

    m_diff_hunk_text = re.search(r"--diff-hunk-text:\s*(#[0-9A-Fa-f]{6})", _CSS)
    m_bg_raised_light = re.search(r"--bg-raised:\s*(#[0-9A-Fa-f]{6})", _CSS)
    assert m_diff_hunk_text and m_bg_raised_light
    contrast = _wcag_contrast(m_diff_hunk_text.group(1), m_bg_raised_light.group(1))
    assert contrast >= 4.5, f"--diff-hunk-text vs --bg-raised (light) is only {contrast:.2f}:1"


def test_wikilink_new_clears_wcag_aa_contrast_against_its_real_backdrop():
    # Regression test for a confirmed minor round-22 audit finding:
    # a.wikilink-new (an unresolved wikilink's actual link TEXT, not just
    # an icon/border) rendered var(--del) directly -- --del (#D73A49,
    # light mode) against --bg-raised (#F5F5F5) measures 4.196:1, below
    # WCAG AA's 4.5:1 floor for normal text, whenever an unresolved
    # [[Missing Page]]-style link renders inside a .callout body or a
    # `<th>` (both `background: var(--bg-raised)`). --del's OTHER use on
    # this backdrop (.callout-danger/-failure/-bug's icon+border) is fine
    # -- that's non-text UI, only needing the 3:1 floor, already
    # documented passing at this same ratio in round 16.
    from moziwiki.templating import _CSS

    assert "a.wikilink-new {" in _CSS
    assert "var(--diff-del-text)" in _CSS.split("a.wikilink-new {", 1)[1].split("}", 1)[0]

    m_diff_del_text = re.search(r"--diff-del-text:\s*(#[0-9A-Fa-f]{6})", _CSS)
    m_bg_raised_light = re.search(r"--bg-raised:\s*(#[0-9A-Fa-f]{6})", _CSS)
    assert m_diff_del_text and m_bg_raised_light
    contrast = _wcag_contrast(m_diff_del_text.group(1), m_bg_raised_light.group(1))
    assert contrast >= 4.5, f"--diff-del-text vs --bg-raised (light) is only {contrast:.2f}:1"


def test_callout_tip_success_icon_and_border_clear_wcag_non_text_contrast():
    # Regression test for a confirmed major round-16 audit finding: the
    # .callout-tip/.callout-success icon glyph and left border colored
    # directly with var(--add) -- but .callout's own background is
    # --bg-raised, not the plain page background an earlier version of
    # this file's own :root comment incorrectly claimed every callout
    # icon/border use of --add/--del sits on. --add (#28A745) measures
    # only 2.87:1 against --bg-raised (#F5F5F5) in light mode, below
    # WCAG 1.4.11's 3:1 floor for non-text UI/graphical content -- fixed
    # by reusing --diff-add-text (already darkened for the identical
    # --bg-raised backdrop requirement, for .diff-add's own use) for
    # these two selectors instead. --del's identical callout use passes
    # by coincidence (4.20:1) and was intentionally left untouched.
    from moziwiki.templating import _CSS

    assert ".callout-tip .callout-title::before" in _CSS
    assert "var(--diff-add-text)" in _CSS.split(".callout-tip .callout-title::before", 1)[1].split("}", 1)[0]

    m_diff_add_text = re.search(r"--diff-add-text:\s*(#[0-9A-Fa-f]{6})", _CSS)
    m_bg_raised_light = re.search(r"--bg-raised:\s*(#[0-9A-Fa-f]{6})", _CSS)
    assert m_diff_add_text and m_bg_raised_light
    contrast = _wcag_contrast(m_diff_add_text.group(1), m_bg_raised_light.group(1))
    assert contrast >= 3.0, f"--diff-add-text vs --bg-raised (light) is only {contrast:.2f}:1"


def test_form_control_borders_clear_wcag_non_text_contrast_in_both_themes():
    # Regression test for a confirmed major round-27 audit finding: every
    # plain (non-solid-accent) form control's border -- textarea.wiki-editor,
    # .wiki-toolbar/.graph-toolbar's input and .diff-form's button elements --
    # used var(--rule) (#E5E7EB light / #27272A dark), a token meant for
    # barely-visible DECORATIVE dividers (table borders, the sidebar/TOC
    # rule) elsewhere in this file. Measured against --bg/--bg-raised (the
    # only backdrops these controls actually sit on), --rule scored only
    # 1.14:1-1.33:1 in both color schemes -- far below WCAG 2.1 SC 1.4.11's
    # 3:1 non-text-contrast minimum for a UI component's own visual
    # boundary, and for the input fields specifically (background:
    # var(--bg), identical to the page) this low-contrast border was the
    # ONLY cue distinguishing "this is a text field" from "empty page".
    # Fixed by introducing --control-border (aliased to the already-
    # sufficiently-contrasted --ink-dim) and applying it to exactly those
    # form-control selectors, leaving --rule's other, genuinely-decorative
    # use sites untouched. Computed against the actual shipped CSS values
    # (extracted from templates._CSS via regex), not hardcoded duplicates.
    #
    # `.editor-toolbar button` is deliberately NOT in the list below, and the
    # omission is the finding's own distinction rather than an oversight:
    # those rest at `border: 1px solid transparent` on a filled toolbar
    # strip, so their border is not what tells a reader they are there -- the
    # strip is. What is listed is every control whose own boundary is the
    # only cue.
    from moziwiki.templating import _CSS

    for selector in (
        ".diff-form button",
        "textarea.wiki-editor",
        '.wiki-toolbar input[type="text"]',
        '.graph-toolbar input[type="text"]',
        ".graph-toolbar button",
        # The editor's own chrome, added with the live preview.
        ".editor-toolbar",
        ".editor-preview-head",
        ".editor-preview",
        ".editor-complete",
    ):
        assert f"{selector} {{" in _CSS, f"selector {selector!r} not found in _CSS"
        rule_body = _CSS.split(f"{selector} {{", 1)[1].split("}", 1)[0]
        assert "var(--control-border)" in rule_body, f"{selector} does not use var(--control-border): {rule_body!r}"

    light_css, dark_css = _CSS.split("@media (prefers-color-scheme: dark)", 1)

    def _hex(pattern: str, css: str) -> str:
        m = re.search(pattern, css)
        assert m, f"pattern {pattern!r} not found"
        return m.group(1)

    ink_dim_light = _hex(r"--ink-dim:\s*(#[0-9A-Fa-f]{6})", light_css)
    ink_dim_dark = _hex(r"--ink-dim:\s*(#[0-9A-Fa-f]{6})", dark_css)
    bg_light = _hex(r"--bg:\s*(#[0-9A-Fa-f]{6})", light_css)
    bg_dark = _hex(r"--bg:\s*(#[0-9A-Fa-f]{6})", dark_css)
    bg_raised_light = _hex(r"--bg-raised:\s*(#[0-9A-Fa-f]{6})", light_css)
    bg_raised_dark = _hex(r"--bg-raised:\s*(#[0-9A-Fa-f]{6})", dark_css)

    assert "--control-border: var(--ink-dim);" in light_css
    assert "--control-border: var(--ink-dim);" in dark_css

    for label, fg, bg in (
        ("light vs --bg", ink_dim_light, bg_light),
        ("light vs --bg-raised", ink_dim_light, bg_raised_light),
        ("dark vs --bg", ink_dim_dark, bg_dark),
        ("dark vs --bg-raised", ink_dim_dark, bg_raised_dark),
    ):
        contrast = _wcag_contrast(fg, bg)
        assert contrast >= 3.0, f"--control-border ({label}) is only {contrast:.2f}:1"


def test_the_office_papers_light_locked_tokens_clear_wcag_contrast(client):
    # The Office preview's document surface -- the Word paper, the paged
    # sheets, and the spreadsheet's cells, column-letter header row and
    # row-number gutter -- is LIGHT in both colour schemes (office.css, THE
    # DOCUMENT SURFACE). Every other guard in this family reads
    # `templating._CSS`, i.e. wiki.css, and none of them covers office.css at
    # all: it is a second stylesheet that only ships on a page carrying an
    # office embed, so a token there had no contrast guard of any kind.
    #
    # Being light-locked is what makes ONE computation cover both themes, and
    # it is also what makes the guard necessary: before this, the surface
    # inherited --ink/--bg/--rule/--accent and got dark mode's values for free.
    # Two of these tokens are deliberately NOT the obvious light one, and both
    # would fail if someone "simplified" them back:
    #   --paper-ink-dim is --diff-hunk-text's #5B6472, not --ink-dim's
    #     #6B7280. The gutter's column letters and row numbers are TEXT on
    #     --paper-raised, where #6B7280 is 4.434:1 -- the identical
    #     --ink-dim-on---bg-raised shortfall rounds 14/21 already fixed for
    #     .diff-hunk and a.wikitag. Light-locking it unfixed would have taken
    #     dark mode from 7.06:1 down to that same failure.
    #   --paper-accent aliases --accent-solid, not --accent, and colours the
    #     selected cell's outline and its highlighted column letter.
    #     --accent's dark value (#4982F3) is 3.64:1 on white -- exactly the
    #     "only ever showed up in dark mode" trap --accent-solid's own :root
    #     comment describes, one surface further on.
    # Computed from the shipped values, resolving the one alias against
    # wiki.css rather than hardcoding a duplicate that could drift.
    from moziwiki.templating import _CSS, _OFFICE_CSS

    surface = _OFFICE_CSS.split(".office-doc, .office-workbook {", 1)[1].split("}", 1)[0]

    def _token(name: str) -> str:
        m = re.search(rf"{name}:\s*(#[0-9A-Fa-f]{{6}}|var\(--[a-z-]+\))", surface)
        assert m, f"{name} is not declared on the surface wrappers"
        value = m.group(1)
        if value.startswith("var("):
            alias = value[4:-1]
            # The alias must be theme-stable, or "one number for both themes"
            # is not true of it. --accent-solid is declared ONLY in :root.
            light, dark = _CSS.split("@media (prefers-color-scheme: dark)", 1)
            assert f"{alias}:" not in dark, f"{name} aliases {alias}, which has a dark value"
            m = re.search(rf"{alias}:\s*(#[0-9A-Fa-f]{{6}})", light)
            assert m, f"{alias} is not a hex in :root"
            value = m.group(1)
        return value

    paper, raised = _token("--paper"), _token("--paper-raised")
    ink, ink_dim = _token("--paper-ink"), _token("--paper-ink-dim")
    accent = _token("--paper-accent")

    for label, fg, bg, floor in (
        # Body text on the sheet and in a cell.
        ("--paper-ink on --paper", ink, paper, 4.5),
        # A dim heading, a pull quote, the "Preview page N of M" label.
        ("--paper-ink-dim on --paper", ink_dim, paper, 4.5),
        # The column letters and the file's own row numbers: text, not chrome.
        ("--paper-ink-dim on --paper-raised", ink_dim, raised, 4.5),
        # The selected cell's highlighted column letter is text; its outline is
        # non-text UI (1.4.11, 3:1) and clears the stricter floor anyway.
        ("--paper-accent on --paper", accent, paper, 4.5),
        ("--paper-accent on --paper-raised", accent, raised, 3.0),
    ):
        contrast = _wcag_contrast(fg, bg)
        assert contrast >= floor, f"{label} is only {contrast:.2f}:1 (needs {floor}:1)"

    # And the frame is still themed, or the paper is not framed by anything.
    # --desk is the one surface token that still flips, and it must still be
    # declared on both sides of the media query.
    assert "--desk:" in _OFFICE_CSS.split("@media (prefers-color-scheme: dark)", 1)[1].split("}", 1)[0]


def _office_css_rules(css: str) -> list[tuple[str, str, str]]:
    """`[(media query, selector, declarations)]` for every rule in a stylesheet.

    Comments go first, or a comment sitting above a rule is captured as part
    of its selector. One `@media` nesting level, which is all `office.css`
    has; a rule outside any at-rule gets `""` for its query.
    """
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    media = r"@media\s*([^{]+)\{((?:[^{}]|\{[^{}]*\})*)\}"
    rules = [
        (block.group(1).strip(), rule.group(1).strip(), rule.group(2))
        for block in re.finditer(media, css)
        for rule in re.finditer(r"([^{}]+)\{([^{}]*)\}", block.group(2))
    ]
    rules += [
        ("", rule.group(1).strip(), rule.group(2))
        for rule in re.finditer(r"([^{}]+)\{([^{}]*)\}", re.sub(media, "", css))
    ]
    return rules


def test_the_office_paper_note_pair_cannot_swap_in_the_paged_state():
    # `office.py` ships the geometry claim as a PAIR -- "The page size is the
    # file's own" and "This window is too narrow ... so this page is shown at
    # the window's width" -- and `office.css` swaps them with a media query
    # rather than with a script, so a reader whose script never ran still gets
    # the true one. The premise of that swap is that a narrow window really
    # does squeeze the paper, and in the PAGED state it does not: `paginate()`
    # runs once, `.office-paged .office-page` beats the phone rule, and
    # `.office-sheet` never reads `--page-squeeze` at all. So a dialog
    # paginated wide and then narrowed (a rotation, a resized window, a zoom)
    # kept 9 sheets of the file's own 816px paper with its own 96px/120px
    # margins while the note under them said the page was shown at the
    # window's width -- the same contradiction the pair exists to prevent,
    # from the other side. Every rule that performs the swap has to say which
    # state it is for.
    from moziwiki.templating import _OFFICE_CSS

    css = re.sub(r"/\*.*?\*/", "", _OFFICE_CSS, flags=re.S)
    sheet = css.split("\n.office-sheet {", 1)[1].split("}", 1)[0]
    assert "--page-squeeze" not in sheet, "the paged sheet now reads the squeeze; this guard's premise is gone"
    paged_page = css.split("\n.office-paged .office-page {", 1)[1].split("}", 1)[0]
    assert "padding: 0" in paged_page, "the paged page no longer overrides the squeezed padding"
    # And it wins over the phone squeeze by ORDER, not by specificity: naming
    # the paper the squeeze may not touch made that selector (0,2,0), the same
    # as `.office-paged .office-page`. Whichever is written second wins.
    assert css.index("\n.office-paged .office-page {") > css.index(".office-page:not(.office-pg-"), (
        "the phone squeeze is written below the paged rule it ties with, so a narrowed window re-flows the sheets"
    )

    swaps = [
        (query, selector, body)
        for query, selector, body in _office_css_rules(_OFFICE_CSS)
        if (".office-note-paper" in selector and "display: none" in body)
        or (".office-note-squeezed" in selector and "display: list-item" in body)
    ]
    assert swaps, "nothing swaps the paper/window pair any more"
    for query, selector, body in swaps:
        assert ":not(.office-paged)" in selector, (
            f"@media {query} {{ {selector} {{{body}}} }} swaps the pair in every state"
        )


def test_no_phone_rule_repaints_the_desk_in_the_paged_state():
    # THE SAME INVARIANT AS THE TEST ABOVE, on the other half of the phone
    # block: a rule whose premise is "the window squeezed the paper" has to
    # say which state it is for, because in the paged state the window
    # squeezes nothing. The note pair was the sentence half; this is the
    # PAINT half, and it was the one still unscoped.
    #
    # `.office-desk`'s phone rule light-locks the desk -- `background:
    # var(--paper)`, `color`, `color-scheme: light` -- on the stated ground
    # that "there is no desk left to frame with, because the sheet is the
    # whole body". True of the squeeze; false of the paged state, where
    # `.office-sheet` never reads `--page-squeeze` and stays the file's own
    # paper. Measured at a 390px viewport with two Letter sheets: the desk was
    # `clientWidth` 390 against `scrollWidth` 816 -- still there, and still
    # the scroller -- and `.office-paged .office-page { background: none }`
    # means the 1.25rem `gap` between sheets is painted by the desk. So the
    # only fill that marks a page boundary was 20px of white paper on a white
    # desk with a `--paper-rule` hairline at 1.24:1, in both themes, where one
    # pixel of window wider it was 19.80:1.
    from moziwiki.templating import _OFFICE_CSS

    css = re.sub(r"/\*.*?\*/", "", _OFFICE_CSS, flags=re.S)
    paged_page = css.split("\n.office-paged .office-page {", 1)[1].split("}", 1)[0]
    assert "background: none" in paged_page, (
        "the paged page paints its own fill now; the gap between sheets is no longer the desk"
    )
    assert "gap:" in paged_page, "the sheets no longer have a gap between them; this guard's premise is gone"

    repaints = [
        (query, selector, body)
        for query, selector, body in _office_css_rules(_OFFICE_CSS)
        if ".office-desk" in selector
        and "max-width" in query
        and re.search(r"\b(background|color|color-scheme)\s*:", body)
    ]
    assert repaints, "nothing repaints the desk at a narrow window any more"
    for query, selector, body in repaints:
        assert ":not(.office-paged)" in selector, (
            f"@media {query} {{ {selector} {{{body}}} }} repaints the desk in every state, "
            "so a dialog paginated wide and then narrowed loses every page boundary"
        )


#: Every paper `office.py` can name, in PIXELS at 96dpi, written out. This is
#: the only place the two halves of the page geometry meet: `office.py` holds
#: the paper in TWIPS and picks a class name, `office.css` holds the number the
#: browser lays out with and never sees a twip. `_PAPERS` is guarded on the
#: Python side and the class NAMES are compared on the CSS side, and neither
#: guard reads a value -- so `.office-pg-a4 { --page-w: 84rem }` shipped an A4
#: document on a 1344px sheet, with a page count computed from it and "The page
#: size is the file's own" underneath, and the suite stayed green (round 50).
#:
#: Absolute, not `_px(_PAPERS[name])`: a table derived from the constant it
#: pins cannot fail when the constant moves, and `_TWIPS_PER_PX` is the second
#: half of the same bridge -- setting it to 16 shifts every `_px()` result and
#: the margin step with it, after which the pair check divides by a measure the
#: stylesheet does not have.
_PAPER_PIXELS = {
    "letter": (816, 1056),
    "letter-land": (1056, 816),
    "legal": (816, 1344),
    "legal-land": (1344, 816),
    "a4": (794, 1123),
    "a4-land": (1123, 794),
    "a5": (559, 794),
    "a5-land": (794, 559),
    "b5": (688, 971),
    "b5-land": (971, 688),
}


def test_every_office_paper_is_the_same_sheet_in_office_py_and_in_office_css():
    """The pixel geometry, on both sides of the bridge and against a written-out
    table.

    `test_the_paper_classes_office_py_can_emit_all_have_a_rule_in_office_css`
    already fails when the two SETS of class names drift. Sizes were the gap:
    every other test that opens `office.css` checks structure
    (`"width: var(--page-w)" in page`), so a rule could carry any number at all.
    """
    from moziwiki import office
    from moziwiki.templating import _OFFICE_CSS

    # 96dpi, integrally: 1440 twips to the inch and 96 pixels to it, so the
    # quarter-inch margin step is exactly 24px. Absolute, because everything
    # below is `_px()` output and would move with it in silence.
    assert office._px(1440) == 96
    assert office._MARGIN_STEP_PX == 24
    rem = 16  # `office.css` writes the geometry in rem at 16px to the rem.

    assert set(_PAPER_PIXELS) == set(office._PAPERS), "a paper was added or renamed without its pixels"
    css = re.sub(r"/\*.*?\*/", "", _OFFICE_CSS, flags=re.S)
    declared = {
        name: (float(w), float(h))
        for name, w, h in re.findall(
            r"\.office-pg-([a-z0-9-]+)\s*\{\s*--page-w:\s*([0-9.]+)rem;\s*--page-h:\s*([0-9.]+)rem;\s*\}", css
        )
    }
    assert set(declared) == set(_PAPER_PIXELS), f"office.css declares {sorted(declared)}"

    for name, (width, height) in _PAPER_PIXELS.items():
        twips_w, twips_h = office._PAPERS[name]
        assert (office._px(twips_w), office._px(twips_h)) == (width, height), name
        assert declared[name] == (width / rem, height / rem), (
            f"office.css lays {name} out at {declared[name]}rem, office.py quantizes it to {width}x{height}px"
        )

    # The margin steps are the same bridge in the other dimension, and the
    # default block is the fallback paper: US Letter portrait, 1in margins,
    # which is 4 steps. A document whose page setup could not be read gets it.
    for steps in range(office._MIN_MARGIN_STEPS, office._MAX_MARGIN_STEPS + 1):
        for axis in ("mv", "mh"):
            found = re.search(rf"\.office-p{axis}-{steps}\s*\{{\s*--page-{axis}:\s*([0-9.]+)rem;\s*\}}", css)
            assert found, f"office-p{axis}-{steps} has no rule"
            assert float(found.group(1)) == steps * office._MARGIN_STEP_PX / rem, f"office-p{axis}-{steps}"
    fallback = re.search(
        r"\.office-doc\s*\{\s*--page-w:\s*([0-9.]+)rem;\s*--page-h:\s*([0-9.]+)rem;"
        r"\s*--page-mv:\s*([0-9.]+)rem;\s*--page-mh:\s*([0-9.]+)rem;\s*\}",
        css,
    )
    assert fallback, "the default page block is gone from office.css"
    assert [float(v) for v in fallback.groups()] == [51.0, 66.0, 6.0, 6.0]
    assert (float(fallback.group(1)) * rem, float(fallback.group(2)) * rem) == _PAPER_PIXELS["letter"]
    assert float(fallback.group(3)) * rem == 4 * office._MARGIN_STEP_PX


def test_no_office_paper_is_squeezed_in_a_window_that_is_wider_than_it_is():
    # THE SQUEEZE AND THE SENTENCE ARE ONE FACT, and one breakpoint served ten
    # papers. `office-pg-a5` is 34.9375rem of paper against a 40rem phone rule,
    # so between 560px and 640px of window the squeeze drew an A5 page at the
    # WINDOW's width -- up to 81px wider than the file's own page, with margins
    # that are neither the file's nor this preview's -- under the note saying
    # the window was too narrow for the file's page size. Both halves false,
    # and one pixel wider the same file was right.
    #
    # Asserted as an equivalence rather than as "the two queries are the same
    # string": for every paper and every interesting window width, this paper
    # is squeezed exactly where the swapped-in sentence says it is, and it is
    # only squeezed where the window really is no wider than the paper. Below
    # the phone breakpoint the dialog is `100vw` and the desk has no padding,
    # so the window width is the width the page has to fit in.
    from moziwiki.templating import _OFFICE_CSS

    css = re.sub(r"/\*.*?\*/", "", _OFFICE_CSS, flags=re.S)
    papers = {
        name: float(width)
        for name, width in re.findall(r"\.office-pg-([a-z0-9-]+)\s*\{\s*--page-w:\s*([0-9.]+)rem", css)
    }
    assert len(papers) >= 10, papers
    not_re = re.compile(r":not\(((?:[^()]|\([^()]*\))*)\)")

    def reached(selector: str) -> set[str]:
        """Which papers a selector can match -- `:not(...)` (and a `:has()`
        inside one) is how a rule excludes the paper it must not squeeze."""
        excluded = {
            paper for group in not_re.findall(selector) for paper in re.findall(r"\.office-pg-([a-z0-9-]+)", group)
        }
        required = set(re.findall(r"\.office-pg-([a-z0-9-]+)", not_re.sub("", selector)))
        return (required or set(papers)) - excluded

    squeezes: list[tuple[float, set[str]]] = []
    swaps: list[tuple[float, set[str]]] = []
    for query, selector, body in _office_css_rules(_OFFICE_CSS):
        squeezing = "--page-squeeze:" in body
        swapping = ".office-note-paper" in selector and "display: none" in body
        if not squeezing and not swapping:
            continue
        limit = re.search(r"max-width:\s*([0-9.]+)rem", query)
        assert limit, f"{selector} squeezes or swaps outside a max-width query: @media {query}"
        (squeezes if squeezing else swaps).append((float(limit.group(1)), reached(selector)))
    assert squeezes and swaps

    edges = {limit for limit, _ in squeezes} | {limit for limit, _ in swaps} | set(papers.values())
    windows = sorted({edge + step for edge in edges for step in (-0.0625, 0.0, 0.0625)} | {max(edges) + 10})
    for paper, width in papers.items():
        for window in windows:
            squeezed = any(window <= limit and paper in group for limit, group in squeezes)
            swapped = any(window <= limit and paper in group for limit, group in swaps)
            assert squeezed == swapped, (
                f"at a {window}rem window an {paper} page is {'squeezed' if squeezed else 'its own size'} "
                f"and the note says the opposite"
            )
            if squeezed:
                assert width >= window, (
                    f"{paper} is {width}rem of paper and is squeezed to a {window}rem window, "
                    "under a note saying the window is too narrow for it"
                )


def test_the_pagination_refusal_names_a_recovery_the_script_actually_performs():
    # `paginate()` refuses when the window has squeezed the sheet it would
    # have measured, and says so -- a refusal nobody is told about leaves the
    # reader looking at the old rendering with no way to know pages were
    # available and declined. The sentence used to read "a wider window shows
    # them", which is a promise this file does not keep: pagination is reached
    # once per fragment load (`initDoc` -> `schedulePagination`), there is no
    # `resize` listener, and the only MediaQueryList here is the outline's. So
    # a refusal at 600px was still on screen, with zero sheets, after widening
    # to 1500px -- by then sitting under the media-query note that had swapped
    # back to "The page size is the file's own", two sentences in one list
    # disagreeing about whether the window is wide enough.
    #
    # Either half may change, but not one without the other: if the crossing
    # ever retries, this test says the sentence has to stop naming reopening.
    from moziwiki.templating import _OFFICE_PREVIEW_JS

    code = re.sub(r"//[^\n]*", "", _OFFICE_PREVIEW_JS)
    retries = 'addEventListener("resize"' in code or code.count("matchMedia(") > 1
    refusal = re.search(r'refuse\(root, "(Pages are not laid out[^"]*)"\)', code)
    assert refusal, "the width refusal no longer says anything"
    if not retries:
        assert "reopen the preview" in refusal.group(1), refusal.group(1)
        assert "wider window shows them" not in refusal.group(1), (
            "the refusal promises a live recovery and nothing re-runs paginate()"
        )
    assert code.count("schedulePagination(") == 2, "pagination is reached from somewhere new; re-check the promise"


def test_the_preview_body_height_is_the_flex_columns_and_not_arithmetic_on_the_header():
    # Regression test for a confirmed round-51 audit finding.
    # `.office-preview-body` used to budget its own height by subtracting a
    # guessed header from the viewport -- `max-height: calc(85vh - 3.5rem)`,
    # and `calc(100dvh - 3.5rem)` at the phone breakpoint. 3.5rem is 56px and
    # the header has never been 56px: it is 63px with a one-line title, and it
    # GREW WITHOUT BOUND until round 52 clamped the title to two lines,
    # because `.office-preview-title` is `overflow-wrap: anywhere` and the
    # embed's own label goes into it verbatim -- every number below was
    # measured in that state. The clamp is not a reason to guess again: 63px
    # is not 56px either, and the test under it is that this file writes no
    # number down at all. What the clamp is for is the sticky outline pane,
    # which cannot take this fix -- see the test below. The surplus was
    # not scrolled but CLIPPED -- `dialog.office-preview-dialog` is `overflow:
    # hidden`, and `dialog.scrollTop` stayed 0 through six wheel events and an
    # End keypress -- and what sits at the bottom of the body is the NOTES,
    # the surface this feature uses to say what it is not showing.
    #
    # Measured in Chromium 151 with the panel scrolled to its end. Before:
    # 1600x1000 short name, header 63px, body 8px past the dialog (absorbed by
    # the notes' own bottom padding); 390x844 with a 41-character name, header
    # 87.4px on two lines, body 31.4px past, and the last line of the last note
    # 16.5px BELOW the dialog's bottom edge, which is also the viewport's;
    # 360x780 the same file, 16.8px lost; 390x844 with a 93-character name,
    # header 149.8px, body 93.8px past. After: the body ends at or above the
    # dialog's bottom edge in all four (-1, 0, 0, 0 px), `dialog.scrollHeight`
    # equals `dialog.clientHeight` in all four (848/848, 780/780, 844/844,
    # 844/844), and the last note's last line box ends above it every time
    # (910.1 < 925, 765.8 < 780, 829.5 < 844, 829.6 < 844).
    #
    # The header is not a number this file can know, so it must not be written
    # down: the dialog is a flex column and the body takes what is left.
    from moziwiki.templating import _OFFICE_CSS

    rules = _office_css_rules(_OFFICE_CSS)
    bodies = [(query, selector, body) for query, selector, body in rules if ".office-preview-body" in selector]
    assert bodies, "the preview body has no rules at all any more"
    for query, selector, body in bodies:
        assert not re.search(r"(?<![-\w])(?:max-)?height\s*:", body), (
            f"@media {query} {{ {selector} {{{body}}} }} sizes the preview body itself; "
            "the header above it has no fixed height, so any such number is a guess that clips the notes"
        )

    flex = [
        (query, selector, body)
        for query, selector, body in rules
        if "office-preview-dialog" in selector and "flex-direction" in body
    ]
    assert len(flex) == 1, [selector for _query, selector, _body in flex]
    query, selector, body = flex[0]
    assert query == "", f"the dialog is only a flex column inside @media {query}"
    assert "[open]" in selector, (
        "a bare `display: flex` on the dialog beats the UA sheet's `dialog:not([open]) { display: none }` "
        "by origin, so the shell would be on screen before anyone clicked the chip"
    )
    assert "column" in body, body
    assert any("flex: 1 1 auto" in b and "min-height: 0" in b for _q, _s, b in bodies), (
        "the body no longer fills the flex column, so it has no height budget at all"
    )
    heads = [b for _q, s, b in rules if ".office-preview-head" in s and "flex:" in b]
    assert any("flex: 0 0 auto" in b for b in heads), (
        "the header can shrink in the flex column now, so the download button is no longer the fixed row"
    )


def test_the_sticky_outline_pane_budgets_against_a_header_that_has_a_ceiling():
    # Regression test for a confirmed round-52 audit finding, and the other
    # half of the test above. The BODY stopped guessing the header in round 51
    # because the flex column hands it its height. The outline pane cannot
    # take that fix and had gone on carrying the retired guess: `.office-doc:
    # has(.office-outline) > .office-outline` was `position: sticky; top: 0;
    # max-height: calc(85vh - 3.5rem)` -- the identical 56px the rule above
    # records as never having been the header's height.
    #
    # A sticky pane must not exceed the SCROLLPORT it is sticky in, and that
    # number is not one CSS can be told here: the dialog is content-sized with
    # a `max-height`, so nothing definite propagates down. Measured in
    # Chromium 151: a probe child of `.office-preview-body` with `height:
    # 100%` computes to 0px, and re-cutting the grid so the desk scrolls
    # (`.office-doc { height: 100%; grid-template-rows: minmax(0, 1fr) auto }`)
    # still laid the document out at its full 18,497.9px against a 675.6px
    # body. So the pane budgets by arithmetic, and the only way arithmetic can
    # be safe is for the header to have a ceiling -- which it did not, because
    # `office_preview.js` puts the embed anchor's own `textContent` (the
    # wikilink's LABEL, page content) into the title verbatim.
    #
    # Measured before, `outline130.docx` with a 252-character label, Chromium
    # 151 at 1400x900 and 1600x1000: header 87.4px, body 675.6px, pane 709px
    # -- 32.4px of it drawn below the dialog's bottom edge and clipped there
    # by `dialog { overflow: hidden }` -- and with the pane scrolled to its own
    # end (`scrollTop === scrollHeight - clientHeight`, 2892 === 2892) the last
    # row "Heading number 119 of the outline" still ended 15.9px past the
    # dialog: half-cut, with nowhere further to scroll. With a 2,000-character
    # label the header was 524.1px at 992x900 and 2,999px at 390x844, where the
    # body was 0px -- a preview showing nothing but its own title.
    #
    # After, at 992x900, 1400x900, 1600x600, 1600x1000 and 390x844 and with
    # labels of 15, 252 and 1,998 characters: the header is 63px or 66.6px,
    # never more; the pane ends 28.4-32px ABOVE the dialog's bottom edge; and
    # the last row ends 44.9px above it in every wide case with a wrapped
    # label, 48.5px with a one-line one. The label is
    # untouched in the DOM (252 and 1,998 characters read back), so the
    # accessible name is still the whole of it.
    from moziwiki.templating import _OFFICE_CSS

    rules = _office_css_rules(_OFFICE_CSS)
    panes = [
        (query, selector, body)
        for query, selector, body in rules
        if ".office-outline" in selector and "position: sticky" in body
    ]
    assert len(panes) == 1, [selector for _query, selector, _body in panes]
    query, selector, body = panes[0]
    cap = re.search(r"max-height:\s*calc\(85vh\s*-\s*([\d.]+)rem\)", body)
    assert cap, f"@media {query} {{ {selector} {{{body}}} }} no longer budgets the sticky pane at all"
    assert cap.group(1) == "6", (
        f"the sticky outline pane budgets 85vh - {cap.group(1)}rem; 3.5rem is the guess the body above "
        "retired, and anything under the header's own ceiling hangs the pane below the dialog"
    )

    titles = [(query, selector, body) for query, selector, body in rules if ".office-preview-title" in selector]
    assert len(titles) == 1, [selector for _query, selector, _body in titles]
    _query, _selector, title = titles[0]
    assert "display: -webkit-box" in title and "-webkit-line-clamp: 2" in title, (
        f"the dialog title is no longer clamped, so a long embed label grows the header without bound: {title}"
    )
    assert "overflow: hidden" in title, title
    ceiling = re.search(r"max-height:\s*([\d.]+)rem", title)
    assert ceiling, (
        f"the title's clamp has no fallback bound: an engine that does not know `display: -webkit-box` "
        f"drops the clamp with it and the header is unbounded again: {title}"
    )
    assert ceiling.group(1) == "4", ceiling.group(1)

    # The arithmetic, in absolute pixels at the 16px root these rem values were
    # measured at. 24px is the header's own `padding: 0.75rem 1rem` top and
    # bottom; 2px is the dialog's two 1px borders, which come out of the same
    # 85vh. The clamped title measures 42.6px, so the header is 66.6px in
    # force; 64px is what it can reach where only the fallback bound applies.
    pane_px = float(cap.group(1)) * 16
    title_px = float(ceiling.group(1)) * 16
    assert (pane_px, title_px) == (96.0, 64.0)
    assert pane_px >= 24 + title_px + 2, (
        f"the pane budgets {pane_px}px against a header that can reach {24 + title_px}px, "
        "so its bottom is drawn below the dialog and clipped"
    )
    assert pane_px >= 24 + 42.6 + 2


def test_unresolved_wikilink_has_non_color_marker(client):
    # Regression test for a confirmed round-6 audit finding: an unresolved
    # ("red-link") wikilink used to be distinguished from a resolved one
    # purely by CSS color, with no icon/glyph/text alternative -- a
    # colorblind/low-vision sighted user had nothing but color to go on.
    #
    # Fixed in round 8: the last two assertions below, on their own, only
    # checked that the CSS rule's *text* appears somewhere in the response --
    # true unconditionally, since page_shell embedded the same global <style>
    # block on every page regardless of content (a module-level constant, see
    # templating.py's `_CSS`), so this would have kept passing even if the
    # wikilink itself never actually got the wikilink-new class at all.
    # Scoping the class check to the real rendered <article> closes that gap.
    #
    # Round 56 moved the sheet out of the response entirely (a `<link>` to
    # `/static/wiki.css`), so those two now read `templating._CSS` -- the same
    # file, asserted where it actually is. What they were always for is the
    # OTHER half of this fix: a non-colour marker has to EXIST in the
    # stylesheet, or the class on the anchor distinguishes nothing to a
    # reader who cannot see the colour. `test_the_stylesheet_the_page_links_
    # is_the_stylesheet_this_process_read` is what keeps that value tied to
    # the bytes a browser gets.
    from moziwiki.templating import _CSS  # noqa: PLC0415

    client.put("/pages/hello.md", json={"content": "[[Missing Page]]\n"})
    resp = client.get("/wiki/hello.md")
    # id="page-content" (round 28) -- see that fix's own regression tests.
    article = resp.text.split('<article id="page-content">', 1)[1].split("</article>", 1)[0]
    assert 'class="wikilink wikilink-new"' in article
    assert "a.wikilink-new::after" in _CSS
    assert 'content: "+"' in _CSS


def test_graph_page_has_keyboard_accessible_fallback_list(client):
    # Regression test for a confirmed round-6 audit finding: the graph
    # canvas only responds to a mouse/touch tap gesture (Cytoscape's own
    # cy.on("tap", "node", ...)), with no tabindex on any node and no
    # keyboard equivalent anywhere -- a keyboard-only or screen-reader user
    # could not reach a single page/tag from this view at all.
    client.put("/pages/hello.md", json={"content": "#greeting [[missing]]\n"})
    resp = client.get("/graph-page")
    assert '<details class="graph-fallback-list">' in resp.text
    fallback = resp.text.split('<details class="graph-fallback-list">', 1)[1].split("</details>", 1)[0]
    assert '<a href="/wiki/hello">hello</a>' in fallback
    assert 'href="/tags/greeting"' in fallback
    assert 'class="wikilink wikilink-new"' in fallback  # the unresolved [[missing]] target


def test_graph_page_fallback_list_absent_for_empty_wiki(client):
    resp = client.get("/graph-page")
    assert '<details class="graph-fallback-list">' not in resp.text


def test_graph_page_fallback_list_respects_focus_and_depth(client):
    # Regression test for a confirmed round-10 audit finding: the fallback
    # list ignored `?focus=`/`?depth=` entirely and always listed the whole
    # wiki, even when the canvas itself was scoped to a small N-hop local
    # neighborhood -- defeating the point of both the local-graph declutter
    # feature and the "keyboard-accessible equivalent" claim for any
    # keyboard/screen-reader user landing on a focused URL.
    #
    # As of round 25, out-of-scope items are present in the DOM but marked
    # `hidden` (not absent entirely) -- see
    # test_graph_page_fallback_list_items_carry_a_data_node_id_for_js_resync
    # below for why (so the client-side Depth +/- buttons have something
    # to un-hide without a page reload) -- so this checks each item's
    # `hidden` state via its own `data-node` marker, not bare substring
    # presence/absence.
    client.put("/pages/hello.md", json={"content": "[[a]]\n"})
    client.put("/pages/a.md", json={"content": "[[b]] #midtag\n"})
    client.put("/pages/b.md", json={"content": "[[c]]\n"})
    client.put("/pages/c.md", json={"content": "leaf\n"})

    resp = client.get("/graph-page", params={"focus": "hello.md", "depth": 1})

    assert resp.status_code == 200
    fallback = resp.text.split('<details class="graph-fallback-list">', 1)[1].split("</details>", 1)[0]
    assert 'data-node="page:hello.md">' in fallback  # visible, no `hidden` attribute
    assert 'data-node="page:a.md">' in fallback  # 1 hop away from hello.md -- visible
    assert 'data-node="page:b.md" hidden>' in fallback  # 2 hops away -- out of the depth=1 radius
    assert 'data-node="page:c.md" hidden>' in fallback  # 3 hops away
    assert 'data-node="tag:midtag">' in fallback  # a.md (in radius) carries it -- visible


def test_graph_page_fallback_list_items_carry_a_data_node_id_for_js_resync(client):
    # Regression test for a confirmed round-25 audit finding: the fallback
    # list's `hidden` state was computed ONCE, server-side, at initial
    # page-render time from the `?focus=`/`?depth=` query params -- but the
    # Depth +/- and "Hide orphans"/"Show tags" controls all mutate
    # visibility client-side, in JS, without a page reload (see
    # _GRAPH_SCRIPT's refreshVisibility()). Before this fix, none of those
    # controls touched the fallback list at all, so a keyboard/screen-reader
    # user who pressed Depth+ saw the CANVAS reveal more nodes while the
    # fallback list silently kept showing the stale, original scope --
    # the "keyboard-accessible equivalent" claim from
    # test_graph_page_has_keyboard_accessible_fallback_list went stale the
    # moment any control was used.
    #
    # Each `<li>` now carries a `data-node="<kind>:<id>"` attribute matching
    # the id scheme _GRAPH_SCRIPT's own cytoscape elements use
    # (`page:<path>` / `unresolved:<target>` / `tag:<name>`), and a new JS
    # function, syncFallbackListVisibility(), re-derives each item's
    # `hidden` state from that same-id cytoscape element's live
    # `.style("display")` -- called at the end of refreshVisibility(), so it
    # re-runs on every depth change and every toggle. This test checks the
    # server-rendered markup and script wiring that function depends on;
    # the actual live re-sync is covered by manual Playwright verification
    # (not automatable here without a JS runtime), not by this test.
    client.put("/pages/hello.md", json={"content": "#greeting [[missing]]\n"})
    resp = client.get("/graph-page")

    assert "function syncFallbackListVisibility()" in resp.text
    refresh_visibility_body = resp.text.split("function refreshVisibility(")[1].split(
        "function syncFallbackListVisibility(",
    )[0]
    assert "syncFallbackListVisibility();" in refresh_visibility_body

    fallback = resp.text.split('<details class="graph-fallback-list">', 1)[1].split("</details>", 1)[0]
    assert 'data-node="page:hello.md"' in fallback
    assert 'data-node="tag:greeting"' in fallback
    assert 'data-node="unresolved:missing.md"' in fallback  # graph.unresolved stores the .md-suffixed target


def test_graph_page_search_box_is_wired_into_the_fallback_list(client):
    # Regression test for a confirmed major round-26 audit finding: typing
    # in #graph-search only ever toggled the CSS class `graph-dim`
    # (opacity) on canvas nodes/edges -- it never touched any element's
    # `display` style, which is the ONLY signal syncFallbackListVisibility()
    # (round 25's own fix, see the test above) read to decide each `<li>`'s
    # `hidden` state. Depth/Hide-orphans/Show-tags all correctly narrow the
    # accessible fallback list; search -- the one feature this file's own
    # docstring explicitly calls out as a first-class graph feature -- had
    # ZERO effect on it, leaving a keyboard-only/screen-reader user (who
    # can't perceive the canvas at all) with a fully labeled, focusable,
    # operable search input that visibly did nothing for the one content
    # channel they can actually use. syncFallbackListVisibility() now also
    # hides an `<li>` whose own text doesn't match the current search
    # query, independent of (in addition to) the canvas-display-based
    # hiding it already did -- verified live end-to-end via Playwright
    # (typed a query matching only one of three pages, confirmed the other
    # two `<li>`s gained `hidden` while the match stayed visible), not
    # just via this static script-content check.
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/graph-page")

    sync_fn_body = resp.text.split("function syncFallbackListVisibility()", 1)[1].split("\n  }\n", 1)[0]
    assert "searchInput.value" in sync_fn_body
    assert "hiddenBySearch" in sync_fn_body
    assert "li.hidden = hiddenByCanvas || hiddenBySearch;" in sync_fn_body


def test_graph_page_fallback_list_shows_everything_without_focus(client):
    # Regression guard for the fix above: the "no focus" (full-wiki) case
    # must be completely unaffected.
    client.put("/pages/hello.md", json={"content": "[[a]]\n"})
    client.put("/pages/a.md", json={"content": "[[b]]\n"})
    client.put("/pages/b.md", json={"content": "[[c]]\n"})
    client.put("/pages/c.md", json={"content": "leaf\n"})

    resp = client.get("/graph-page")

    fallback = resp.text.split('<details class="graph-fallback-list">', 1)[1].split("</details>", 1)[0]
    for path in ("hello.md", "a.md", "b.md", "c.md"):
        assert path in fallback


# -- regression tests for round-32 audit findings -------------------------


def test_graph_page_fallback_list_search_matches_the_same_text_as_the_canvas(client):
    # Regression test for a confirmed medium round-32 audit finding: the
    # canvas search-dim check (refreshVisibility()) compares the query
    # against each PAGE node's cytoscape `label` data, which has its
    # ".md" suffix stripped (`label: id.replace(/\.md$/, "")`) -- but
    # syncFallbackListVisibility()'s own `hiddenBySearch` check used to
    # compare against `li.textContent`, which is the FULL path INCLUDING
    # ".md" (via _page_link()). Searching "hello.md" -- the name shown
    # everywhere else in this app (sidebar, page list, backlinks) --
    # dimmed a page on the canvas while the fallback list wrongly kept it
    # visible, for the identical node on the identical page load. Fixed
    # by reusing the canvas element's own `label` data field instead of
    # a second, independently-computed string -- verified live end-to-end
    # via Playwright (see this test's own docstring in the session log:
    # typed "hello.md" with only hello.md/world.md/foo.md present,
    # confirmed the canvas dims hello.md's node AND the fallback list
    # hides hello.md's <li>, in agreement).
    client.put("/pages/hello.md", json={"content": "hi\n"})
    resp = client.get("/graph-page")

    sync_fn_body = resp.text.split("function syncFallbackListVisibility()", 1)[1].split("\n  }\n", 1)[0]
    assert 'const label = el.empty() ? "" : String(el.data("label"));' in sync_fn_body
    assert "!label.toLowerCase().includes(query)" in sync_fn_body
    # The OLD, buggy comparison must be gone from the actual code (it may
    # still be mentioned in this function's own explanatory comments).
    assert "!li.textContent.toLowerCase().includes(query)" not in sync_fn_body


def test_graph_page_fallback_sections_can_be_hidden_as_a_whole_when_empty(client):
    # Regression test for a confirmed round-33 audit finding: the
    # "Pages"/"Not created yet"/"Tags" <h3> section headings were only
    # ever decided once, server-side, based on whether each category was
    # non-empty overall -- syncFallbackListVisibility() only ever toggled
    # individual <li>s, with nothing re-checking whether a whole
    # section's <ul> just became empty (e.g. from a non-matching search
    # query) and hiding the now-orphaned heading. Unlike every other list
    # surface in this app (page list, tag view, backlinks all show an
    # explicit empty-state <li>), a screen-reader user landed on a
    # heading followed by silence. Fixed by wrapping each section in a
    # `<section class="graph-fallback-section">` syncFallbackListVisibility()
    # can hide as a whole once every <li> inside it is hidden -- verified
    # live end-to-end via Playwright (typed a non-matching query with one
    # real page and no tags shown, confirmed the "Pages" section's whole
    # `hidden` attribute got set, and confirmed it reappears once the
    # query is cleared).
    client.put("/pages/hello.md", json={"content": "hi #tag1\n"})
    resp = client.get("/graph-page")

    assert '<section class="graph-fallback-section">' in resp.text
    # Both the heading and its <ul> must live inside the SAME section
    # wrapper the client-side fix hides as one unit.
    section = resp.text.split('<section class="graph-fallback-section">', 1)[1].split("</section>", 1)[0]
    assert "<h3>Pages</h3>" in section
    assert ">hello<" in section

    sync_fn_body = resp.text.split("function syncFallbackListVisibility()", 1)[1].split("\n  }\n", 1)[0]
    assert "graph-fallback-section" in sync_fn_body
    assert "section.hidden = " in sync_fn_body


# -- the inline scripts, and the docstring that says which ones there are ------


def test_the_views_docstring_names_every_inline_script_this_app_ships():
    """`views.py`'s module docstring has now rotted twice about this, in two
    different ways, which is why it is a test's business and not prose's.

    Round 47 found it saying the inline JavaScript lived in "two places"
    while there were four, and replaced the COUNT with a property: the inline
    JavaScript this app ships IS the set of `.js` files under
    `templates/js/`. Round 48 then found the sentence beside the property had
    rotted the same way -- "the other two", written when there were two left
    to name and read past `office_preview.js` once there were three. A
    property is only as good as the prose around it stays true.

    So both halves are pinned here, and the enumeration is allowed to BE an
    enumeration again because this fails when it drifts:

    * every file in that directory is named in the docstring, and the
      docstring names nothing that is not in it;
    * every file in that directory is really shipped -- read into a
      `templating.env` global and interpolated by a template -- and no
      global carries a script from anywhere else. That is the property
      itself, and without it a `.js` file could sit in that directory
      documented and dead, or a sixth script could be inlined from outside it
      with the docstring still passing the first check.
    """
    from moziwiki import templating
    from moziwiki.routers import views

    js_dir = templating.TEMPLATE_DIR / "js"
    files = sorted(path.name for path in js_dir.glob("*.js"))
    assert len(files) >= 5, files

    # The scan reads lowercase snake-case filenames out of prose, which is
    # what every file in this directory is named -- asserted, because a
    # `Foo.js` would be invisible to it and the check would then pass by not
    # looking. It is also what keeps the scan off "Cytoscape.js" in the
    # sentence about the graph page: that is a library's name, and the
    # vendored bundle it refers to is not one of these files.
    assert [name for name in files if not re.fullmatch(r"[a-z0-9_]+\.js", name)] == []

    named = set(re.findall(r"\b[a-z0-9_]+\.js\b", views.__doc__ or ""))
    assert named == set(files), f"docstring names {sorted(named)}, the directory holds {files}"

    scripts = {name: (js_dir / name).read_text(encoding="utf-8") for name in files}
    exposed = {name: value for name, value in templating.env.globals.items() if name.endswith("_JS")}
    assert sorted(exposed.values()) == sorted(scripts.values()), sorted(exposed)

    templates = "\n".join(path.read_text(encoding="utf-8") for path in templating.TEMPLATE_DIR.glob("*.html"))
    unused = [name for name in exposed if "{{ " + name + " }}" not in templates]
    assert unused == [], f"read at import and inlined by nothing: {unused}"


# -- mermaid: the same per-page asset gate KaTeX has, for a much bigger bundle --


def test_wiki_page_view_includes_mermaid_only_when_page_has_a_diagram(client):
    # The vendored bundle is 3.5 MB -- ~9x cytoscape and by far the heaviest
    # asset this app can send. A page without diagrams must not pay for it.
    client.put("/pages/diagram.md", json={"content": "```mermaid\nflowchart TD\n  A --> B\n```\n"})
    client.put("/pages/plain-page.md", json={"content": "no diagram here\n"})

    with_diagram = client.get("/wiki/diagram.md")
    without = client.get("/wiki/plain-page.md")

    assert "vendor/mermaid.min.js" in with_diagram.text
    assert "vendor/mermaid.min.js" not in without.text


def test_wiki_page_view_mermaid_detection_is_not_spoofable_by_literal_text(client):
    # Same property the KaTeX detection test above pins, for the same reason:
    # views.py checks the rendered HTML for render.MERMAID_BLOCK_MARKER, which
    # is only safe because escape=True escapes '"' on every text-bearing path,
    # so prose (or a code fence) containing that literal tag can never make
    # the unescaped substring appear.
    client.put(
        "/pages/mermaid-spoof.md",
        json={"content": 'Talking about <pre class="mermaid"> in prose.\n\n```html\n<pre class="mermaid">\n```\n'},
    )
    resp = client.get("/wiki/mermaid-spoof.md")
    assert "vendor/mermaid.min.js" not in resp.text


def test_mermaid_run_is_scoped_to_page_content_not_the_whole_document(client):
    # Same scoping requirement round 28 established for KaTeX (see the test
    # above): this app has no auth and page paths are near-unrestricted, so
    # anything that scans the whole document also scans the sidebar's list of
    # every page name in the wiki. #page-content is the one element that can
    # hold a <pre class="mermaid"> this server rendered.
    client.put("/pages/scoped.md", json={"content": "```mermaid\nflowchart TD\n  A --> B\n```\n"})
    resp = client.get("/wiki/scoped.md")
    # The selector the init script actually queries with, and the fact that
    # run() is handed that scoped node set rather than left to auto-scan.
    #
    # Two lines, not the one literal this was, because the scope became an
    # ARGUMENT when the editor's live preview grew a second caller (the
    # preview pane is a different element holding the same fragment). The
    # scoping property is unchanged and is what these pin: the query is run
    # against an element, `#page-content` is what it falls back to when no
    # caller names one, and the whole document is still never scanned.
    assert 'document.getElementById("page-content")' in resp.text
    assert 'scope.querySelectorAll("pre.mermaid")' in resp.text
    assert "mermaid.run({ nodes: nodes" in resp.text
    assert "startOnLoad: false" in resp.text
    # `(document.body` -- the call-site shape -- not a bare "document.body"
    # substring: the init script's own comment explains why it does NOT scan
    # the whole document, and that prose mentions `document.body` by name. An
    # unscoped substring check would fail on the comment that documents the
    # fix, which is the same trap the graph-banner tests above guard against.
    assert "(document.body" not in resp.text


def test_mermaid_is_initialized_with_a_pinned_security_level(client):
    # Diagram text is author-controlled and this app has no real auth, so
    # HTML labels and click-handler directives must stay sanitized. "strict"
    # is mermaid's default today; pinning it means a future default change
    # cannot quietly turn page content into markup.
    client.put("/pages/secure-diagram.md", json={"content": "```mermaid\nflowchart TD\n  A --> B\n```\n"})
    resp = client.get("/wiki/secure-diagram.md")
    assert 'securityLevel: "strict"' in resp.text


def test_mermaid_bundle_is_served_from_the_vendored_static_mount(client):
    # The <script src> hard-codes this path; a rename would 404 silently and
    # every diagram would degrade to source text with nothing pointing at why.
    resp = client.get("/static/vendor/mermaid.min.js")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith(("text/javascript", "application/javascript"))


# --- frontmatter aliases in the rendered page (docs/SPEC.md §8) -----------


def _write(client, path: str, content: str) -> None:
    assert client.put(f"/pages/{path}", json={"content": content}).status_code in (200, 201)


def test_alias_link_renders_as_a_real_link_not_a_red_one(client):
    """The gap this closes: `[[System Overview]]` opened fine in Obsidian and
    rendered as "Page not created yet" on the web. That divergence is the
    whole of docs/SPEC.md §8."""
    _write(client, "System-Overview.md", '---\naliases: ["System Overview"]\n---\n# Overview\n')
    _write(client, "Intro.md", "Read [[System Overview]].\n")

    html = client.get("/wiki/Intro.md").text

    assert '<a class="wikilink" href="/wiki/System-Overview">System Overview</a>' in html
    assert "wikilink-new" not in _page_content(html)


def test_korean_alias_link_renders_as_a_real_link(client):
    """This deployment's aliases are largely Korean (the linkBrain import),
    which is also where NFC/NFD divergence between editors is real."""
    _write(client, "System-Overview.md", '---\naliases: ["시스템 개요"]\n---\n# Overview\n')
    _write(client, "Intro.md", "Read [[시스템 개요]].\n")

    assert '<a class="wikilink" href="/wiki/System-Overview">시스템 개요</a>' in client.get("/wiki/Intro.md").text


def test_a_genuinely_missing_page_is_still_a_red_link(client):
    """The alias fallback must not make every unresolved link look resolved."""
    _write(client, "Real.md", '---\naliases: ["Alias"]\n---\nx\n')
    _write(client, "Intro.md", "See [[Alias]] and [[Ghost]].\n")

    content = _page_content(client.get("/wiki/Intro.md").text)

    assert 'title="Page not created yet"' in content
    assert content.count("wikilink-new") == 1


def test_alias_embed_transcludes_the_aliased_page(client):
    """`![[...]]` resolves through the same path, so an alias-form embed has
    to pull real content in rather than rendering the missing-embed box."""
    _write(client, "Note.md", '---\naliases: ["The Note"]\n---\nembedded body text\n')
    _write(client, "Host.md", "![[The Note]]\n")

    content = _page_content(client.get("/wiki/Host.md").text)

    assert "embedded body text" in content
    assert "wiki-embed-missing" not in content


def test_page_links_field_resolves_aliases(client):
    _write(client, "System-Overview.md", '---\naliases: ["System Overview"]\n---\nx\n')
    _write(client, "Intro.md", "Read [[System Overview]].\n")

    assert client.get("/pages/Intro.md").json()["links"] == ["System-Overview.md"]


# --- search: the JSON endpoint and the screen it exists for ---------------


def test_search_endpoint_returns_hits_with_matching_lines(client):
    client.put("/pages/Arch.md", json={"content": "# Arch\n\nThe scheduler runs nightly.\n"})
    client.put("/pages/Other.md", json={"content": "unrelated\n"})

    body = client.get("/search?q=nightly").json()

    assert body["query"] == "nightly"
    assert body["hits"] == [{"path": "Arch.md", "lines": ["The scheduler runs nightly."], "unreadable": False}]
    assert body["truncated"] is False


def test_search_endpoint_reports_truncation(client):
    for i in range(5):
        client.put(f"/pages/p{i}.md", json={"content": "needle\n"})

    body = client.get("/search?q=needle&limit=3").json()

    assert len(body["hits"]) == 3
    assert body["truncated"] is True


@pytest.mark.parametrize("qs", ["q=", "", "q=x&limit=0"])
def test_search_endpoint_rejects_a_blank_or_nonsense_query(client, qs):
    """A blank `q` matches every line of every page. Storage answers `[]`;
    the HTTP layer's job is to say the request was wrong."""
    assert client.get(f"/search?{qs}").status_code == 422


def test_search_page_renders_the_three_distinct_empty_states(client):
    """ "You haven't searched yet" and "your search found nothing" are
    different situations for a reader -- collapsing them into one "No
    results" makes an untouched page look like a failed search."""
    client.put("/pages/Arch.md", json={"content": "The scheduler runs nightly.\n"})

    no_query = _page_wrap(client.get("/wiki?action=fullsearch").text)
    assert "Type a word or phrase" in no_query

    no_hits = _page_wrap(client.get("/wiki?action=fullsearch&value=zzzz").text)
    assert "No pages match" in no_hits

    hits = _page_wrap(client.get("/wiki?action=fullsearch&value=nightly").text)
    assert "1 page matching" in hits
    assert "The scheduler runs nightly." in hits
    assert 'href="/wiki/Arch"' in hits


def test_search_page_with_no_query_is_not_an_error(client):
    """Reaching this screen with no query is the normal way to arrive (the
    header's Search button, a bookmark) -- answering it with the JSON
    endpoint's 422 instead of a search box would be absurd."""
    assert client.get("/wiki?action=titlesearch").status_code == 200
    assert client.get("/wiki?action=fullsearch").status_code == 200


def test_search_page_shows_a_name_only_match_without_pretending_it_had_lines(client):
    client.put("/pages/scheduler.md", json={"content": "unrelated body\n"})

    assert "matched by name" in _page_wrap(client.get("/wiki?action=fullsearch&value=scheduler").text)


def test_the_search_screen_finds_names_and_links_to_the_search_through_the_text(client):
    for name in ("notes/scheduler", "notes/schedule", "Other"):
        client.put(f"/pages/{name}.md", json={"content": "runs nightly\n"})
    find = "/wiki?action=titlesearch"
    assert "part of a page's name" in unescape(_page_wrap(client.get(find).text))

    by_name = _page_wrap(client.get(f"{find}&value=sched").text)
    assert 'href="/wiki/notes/scheduler"' in by_name and "2 pages matching" in by_name
    assert "No pages match" in _page_wrap(client.get(f"{find}&value=nightly").text)

    form = _page_wrap(client.get(f"{find}&value=a%26b+c").text)
    other = unescape(re.search(r'href="(/wiki\?action=[^"]*)"', form)[1])
    assert other == "/wiki?action=fullsearch&value=a%26b%20c"
    text = _page_wrap(client.get(other).text)
    # Searching again from there stays in the text.
    assert 'name="action" value="fullsearch"' in text
    assert 'href="/wiki?action=titlesearch&amp;value=a%26b%20c"' in text


def test_the_only_page_of_that_name_is_opened(client):
    client.put("/pages/notes/scheduler.md", json={"content": "x\n"})
    answer = client.get("/wiki?action=titlesearch&value=sched", follow_redirects=False)
    assert (answer.status_code, answer.headers["location"]) == (307, "/wiki/notes/scheduler")


def test_names_are_suggested_without_opening_a_page(client, monkeypatch):
    client.put("/pages/notes/회의록 1.md", json={"content": "x\n"})
    monkeypatch.setattr(LocalFileStorage, "read_page", None)
    found = client.get("/wiki", params={"action": "titlesearch", "q": "ㅎㅇㄹ"}).json()
    assert found == [{"name": "notes/회의록 1", "url": "/wiki/notes/%ED%9A%8C%EC%9D%98%EB%A1%9D%201"}]
    assert client.get("/wiki?action=titlesearch&q=+").json() == []


def test_the_old_address_of_the_search_still_searches_the_text(client):
    answer = client.get("/search-page?q=a%26b+c", follow_redirects=False)
    assert answer.headers["location"] == "/wiki?action=fullsearch&value=a%26b%20c"


def test_every_screen_carries_the_search_form(client):
    """The point of lifting search out of the MCP layer: it has to be
    reachable by a person, from anywhere, not just by an agent."""
    client.put("/pages/Arch.md", json={"content": "x\n"})
    for url in ("/wiki", "/wiki/Arch.md", "/wiki/Arch.md/edit", "/recent-changes-page", "/graph-page", "/tags/x"):
        assert 'name="action" value="titlesearch"' in client.get(url).text, url


def test_search_form_ids_do_not_collide_on_the_search_screen(client):
    """The screen renders its own form while the header renders another --
    two elements with one id is invalid HTML and breaks the <label for=>
    association for screen readers."""
    assert client.get("/wiki?action=titlesearch").text.count('id="site-search"') == 1


# --- check-links ----------------------------------------------------------


def test_check_links_endpoint_reports_unresolved_targets(client):
    client.put("/pages/Real.md", json={"content": "x\n"})

    body = client.post("/check-links", json={"content": "[[Real.md]] and [[Ghost]].\n"}).json()

    assert body == {"unresolved": ["Ghost.md"], "unresolved_assets": [], "ok": False}


def test_check_links_endpoint_honours_aliases_and_self_links(client):
    client.put("/pages/System-Overview.md", json={"content": '---\naliases: ["System Overview"]\n---\nx\n'})

    alias = client.post("/check-links", json={"content": "[[System Overview]]\n"}).json()
    self_link = client.post("/check-links", json={"content": "[[Draft.md]]\n", "path": "Draft.md"}).json()

    assert alias == {"unresolved": [], "unresolved_assets": [], "ok": True}
    assert self_link == {"unresolved": [], "unresolved_assets": [], "ok": True}


def test_check_links_endpoint_reports_a_broken_attachment_separately(client, tmp_path):
    """The whole reason this is a second list. A missing attachment reported
    among `unresolved` would arrive as `missing.png.md` and send the author
    off to create a page that should never exist."""
    (tmp_path / "wiki" / "attachments").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "attachments" / "diagram.png").write_bytes(b"png")

    body = client.post("/check-links", json={"content": "![[diagram.png]] and ![[missing.png]]\n"}).json()

    assert body == {"unresolved": [], "unresolved_assets": ["missing.png"], "ok": False}
    assert "missing.png.md" not in str(body), "a missing image must never be reported as a missing page"


def test_check_links_endpoint_is_not_ok_when_only_an_image_is_broken(client, tmp_path):
    """`ok` means "nothing is broken", not "no page is broken". Nothing else
    in the stack reports a broken image -- a browser just draws one."""
    body = client.post("/check-links", json={"content": "![[missing.png]]\n"}).json()

    assert body["ok"] is False


def test_check_links_endpoint_never_writes_anything(client):
    client.post("/check-links", json={"content": "[[Ghost]]\n", "path": "Draft.md"})

    assert client.get("/pages/Draft.md").status_code == 404


# --- ambiguous-targets ----------------------------------------------------
def test_the_two_closed_domains_are_published_as_enums_not_bare_strings(client):
    """`verdict` and `kind` have three and two possible values, and both cross
    the JSON boundary to reach an agent. `snapshot_status.State` is the shape
    this repo already uses for that -- a `Literal`, so the contract is
    checkable rather than described in prose an OpenAPI client cannot read.
    Both shipped as bare `str` first."""
    schemas = client.app.openapi()["components"]["schemas"]

    def enum_of(model: str, field: str) -> list[str]:
        prop = schemas[model]["properties"][field]
        ref = prop.get("$ref") or prop.get("allOf", [{}])[0].get("$ref")
        return (schemas[ref.rsplit("/", 1)[-1]] if ref else prop)["enum"]

    assert enum_of("ExternalChangeRead", "verdict") == ["deleted", "renamed", "unclear"]
    assert enum_of("AmbiguousTargetRead", "kind") == ["filename", "alias"]


def test_ambiguous_targets_endpoint_reports_the_collision_and_the_winner(client):
    client.put("/pages/linkbrain/Overview.md", json={"content": "a\n", "author": "alice"})
    client.put("/pages/archive/Overview.md", json={"content": "b\n", "author": "alice"})

    body = client.get("/ambiguous-targets").json()

    assert body["pages"] == 2
    assert body["targets"] == [
        {
            "target": "Overview.md",
            "kind": "filename",
            "candidates": ["archive/Overview.md", "linkbrain/Overview.md"],
            "resolves_to": "archive/Overview.md",
        }
    ]


def test_ambiguous_targets_endpoint_reports_a_duplicated_alias(client):
    """The other tie-break, over HTTP. Two pages claiming one alias is a typo
    an author fixes -- but only if something says it happened."""
    client.put("/pages/zeta/A.md", json={"content": '---\naliases: ["Shared"]\n---\nx\n', "author": "alice"})
    client.put("/pages/alpha/B.md", json={"content": '---\naliases: ["Shared"]\n---\ny\n', "author": "alice"})

    body = client.get("/ambiguous-targets").json()

    assert body["targets"] == [
        {
            "target": "Shared",
            "kind": "alias",
            "candidates": ["alpha/B.md", "zeta/A.md"],
            "resolves_to": "alpha/B.md",
        }
    ]


def test_ambiguous_targets_endpoint_needs_no_filesystem_backend(client):
    """No 501 branch, unlike its two neighbours: this needs only the page
    listing, which every backend has to answer."""
    from unittest.mock import MagicMock

    from moziwiki.dependencies import get_storage
    from moziwiki.storage.base import WikiStorage

    stub = MagicMock(spec=WikiStorage)
    stub.list_page_paths.return_value = ["zeta/Dup.md", "alpha/Dup.md"]
    stub.alias_index.return_value = dict
    # The CONCRETE method off the ABC, driven by nothing but that listing --
    # a `return_value` computed before the listing was set would have passed
    # on MagicMock's empty default `__iter__` while proving nothing.
    stub.ambiguous_targets.side_effect = lambda: WikiStorage.ambiguous_targets(stub)
    client.app.dependency_overrides[get_storage] = lambda: stub

    body = client.get("/ambiguous-targets").json()

    assert body == {
        "pages": 2,
        "targets": [
            {
                "target": "Dup.md",
                "kind": "filename",
                "candidates": ["alpha/Dup.md", "zeta/Dup.md"],
                "resolves_to": "alpha/Dup.md",
            }
        ],
    }


# --- external-changes -----------------------------------------------------
def test_the_two_filesystem_only_reports_501_on_a_backend_without_one(client):
    """Both endpoints answer a question about files on disk, so a backend that
    keeps pages elsewhere cannot answer it -- and must not answer `[]`, which
    would read as "nothing to report" rather than "cannot report".

    Covers `orphan-assets` alongside `external-changes`: the sibling shipped
    with this branch untested, and "the other one has no test either" is not a
    reason for a second one to go without."""
    from unittest.mock import MagicMock

    from moziwiki.dependencies import get_storage
    from moziwiki.storage.base import WikiStorage

    client.app.dependency_overrides[get_storage] = lambda: MagicMock(spec=WikiStorage)

    for path in ("/external-changes", "/orphan-assets"):
        response = client.get(path)
        assert response.status_code == 501, path
        assert response.json()["detail"], "and it says why"


def test_external_changes_endpoint_is_empty_on_a_wiki_edited_only_through_it(client):
    client.put("/pages/Doc.md", json={"content": "content\n", "author": "alice"})

    body = client.get("/external-changes").json()

    assert body == {"changes": [], "scanned": 0, "unscanned": [], "complete": True}


def test_external_changes_endpoint_tells_a_rename_from_a_delete(client, tmp_path):
    """Both are invisible to `reconcile`, which walks live pages -- and they
    need different fixes, so the endpoint that surfaces them has to say which
    is which. Asserted through HTTP because that is where a person meets it."""
    client.put("/pages/Gone.md", json={"content": "first unique body\n", "author": "alice"})
    client.put("/pages/Old.md", json={"content": "second unique body\n", "author": "alice"})
    (tmp_path / "wiki" / "Gone.md").unlink()
    (tmp_path / "wiki" / "Old.md").rename(tmp_path / "wiki" / "New.md")

    body = client.get("/external-changes").json()

    verdicts = {c["path"]: (c["verdict"], c["moved_to"]) for c in body["changes"]}
    assert verdicts == {"Gone.md": ("deleted", None), "Old.md": ("renamed", "New.md")}
    assert body["complete"] is True
    assert all(c["reason"] for c in body["changes"]), "every verdict carries the sentence behind it"


def test_external_changes_endpoint_writes_nothing(client, tmp_path):
    """READ ONLY is the decision, not an unfinished edge: this runs unattended
    behind the snapshot timer, where a wrong verdict applied would be committed
    and snapshotted before anyone looked."""
    client.put("/pages/Old.md", json={"content": "unique body\n", "author": "alice"})
    (tmp_path / "wiki" / "Old.md").rename(tmp_path / "wiki" / "New.md")

    assert client.get("/external-changes").json()["changes"][0]["verdict"] == "renamed"

    assert client.get("/pages/Old.md").status_code == 404, "no tombstone was recorded"
    assert (tmp_path / "wiki" / ".srcs" / "Old.md.srcs").exists(), "and the orphaned history is still there"
    assert not (tmp_path / "wiki" / ".srcs" / "New.md.srcs").exists(), "and nothing was moved onto the new path"


def test_a_page_deleted_through_the_api_is_not_an_external_change(client):
    client.put("/pages/Doc.md", json={"content": "content\n", "author": "alice"})
    version = client.get("/pages/Doc.md").json()["version"]
    client.request("DELETE", "/pages/Doc.md", json={"author": "alice"}, headers={"If-Match": version})

    assert client.get("/external-changes").json()["changes"] == []


# --- orphan-assets --------------------------------------------------------


def test_orphan_assets_endpoint_reports_unused_attachments(client, tmp_path):
    (tmp_path / "wiki" / "attachments").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "attachments" / "used.png").write_bytes(b"x")
    (tmp_path / "wiki" / "attachments" / "lonely.png").write_bytes(b"x")
    client.put("/pages/Doc.md", json={"content": "![[used.png]]\n", "author": "alice"})

    body = client.get("/orphan-assets").json()

    assert body == {
        "orphans": ["attachments/lonely.png"],
        "assets": 2,
        "scanned": 1,
        "unscanned": [],
        "complete": True,
    }


def test_orphan_assets_endpoint_does_not_offer_up_a_displayed_image(client, tmp_path):
    """The end-to-end shape of the bug this endpoint shipped with: the page
    DISPLAYS the image and the asset route SERVES it, while the report called
    it deletable. Asserted through HTTP rather than at the storage layer,
    because that is the only place all three statements are visible at once."""
    (tmp_path / "wiki" / "attachments").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "attachments" / "shown.png").write_bytes(b"realbytes")
    client.put("/pages/Doc.md", json={"content": "![a](/assets/attachments/shown.png)\n", "author": "alice"})

    assert client.get("/assets/attachments/shown.png").status_code == 200
    assert "/assets/attachments/shown.png" in client.get("/wiki/Doc.md").text
    assert client.get("/orphan-assets").json()["orphans"] == []


def test_orphan_assets_endpoint_flags_itself_incomplete(client, tmp_path):
    """`complete` is the field that matters: this list gets read as "safe to
    delete", so a page whose embeds went unseen has to be visible in the
    answer rather than silently shortening it."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "photo.png").write_bytes(b"x")
    (tmp_path / "wiki" / "Bad.md").write_bytes(b"\xff\xfe not utf-8 \x00")

    body = client.get("/orphan-assets").json()

    assert body["complete"] is False
    assert body["unscanned"] == ["Bad.md"]


# --- reconcile ------------------------------------------------------------


def test_reconcile_endpoint_captures_an_out_of_band_edit(client, tmp_path):
    client.put("/pages/Notes.md", json={"content": "before\n"})
    (tmp_path / "wiki" / "Notes.md").write_text("edited in obsidian\n", encoding="utf-8")

    body = client.post("/reconcile").json()

    assert body["scanned"] == 1
    assert body["in_sync"] == 0
    assert [p["path"] for p in body["captured"]] == ["Notes.md"]
    assert body["captured"][0]["author"] == "(external edit)"
    assert body["skipped"] == []
    assert body["failed"] == []
    # and it is now a real version, visible in the wiki-wide feed
    assert client.get("/recent-changes").json()[0]["author"] == "(external edit)"


def test_reconcile_endpoint_over_a_clean_wiki_reports_everything_in_sync(client):
    client.put("/pages/A.md", json={"content": "a\n"})
    client.put("/pages/B.md", json={"content": "b\n"})

    body = client.post("/reconcile").json()

    assert body == {"scanned": 2, "captured": [], "skipped": [], "failed": [], "in_sync": 2}


def test_reconcile_endpoint_is_a_post_not_a_get(client):
    """A read endpoint that commits to history as a side effect is a
    surprise nobody can opt out of -- including health checks and crawlers."""
    assert client.get("/reconcile").status_code == 405


def test_reconcile_endpoint_does_not_require_a_write_precondition(client, tmp_path):
    """`WIKI_REQUIRE_WRITE_PRECONDITIONS` guards against clobbering someone
    else's edit. A sweep clobbers nothing -- it only ever appends the
    content already on disk -- so there is no version for a caller to
    declare, and demanding one would make the endpoint uncallable."""
    client.put("/pages/P.md", json={"content": "one\n"})
    (tmp_path / "wiki" / "P.md").write_text("drifted\n", encoding="utf-8")

    response = client.post("/reconcile")

    assert response.status_code == 200
    assert [p["path"] for p in response.json()["captured"]] == ["P.md"]


# --- move -----------------------------------------------------------------


def test_move_endpoint_carries_history_and_leaves_a_tombstone(client):
    client.put("/pages/Old.md", json={"content": "v1\n"})
    client.put("/pages/Old.md", json={"content": "v2\n"}, headers={"If-Match": '"1.0"'})

    body = client.post("/pages/Old.md/move", json={"to": "docs/New.md"}).json()

    assert body["path"] == "docs/New.md"
    assert body["old_path"] == "Old.md"
    assert body["version"] == "1.1", "the history came with it, so numbering continues"
    assert client.get("/pages/docs/New.md").json()["content"] == "v2\n"
    assert len(client.get("/pages/docs/New.md/history").json()) == 2
    # the old path reports the page as gone, but says where it went
    assert client.get("/pages/Old.md").status_code == 404
    assert client.get("/pages/Old.md/history").json()[0]["message"] == "[moved to docs/New.md]"


def test_move_endpoint_reports_backlinks_and_can_rewrite_them(client):
    client.put("/pages/Old.md", json={"content": "x\n"})
    client.put("/pages/Hub.md", json={"content": "See [[Old]].\n"})

    reported = client.post("/pages/Old.md/move", json={"to": "A.md"}).json()
    assert reported["backlinks"] == ["Hub.md"]
    assert reported["rewritten"] == []
    assert client.get("/pages/Hub.md").json()["content"] == "See [[Old]].\n"

    rewritten = client.post("/pages/A.md/move", json={"to": "B.md", "rewrite_links": True}).json()
    assert rewritten["rewritten"] == []
    assert client.get("/pages/Hub.md").json()["content"] == "See [[Old]].\n", "the link was already red"


def test_move_endpoint_rewrites_a_live_backlink_when_asked(client):
    client.put("/pages/Old.md", json={"content": "x\n"})
    client.put("/pages/Hub.md", json={"content": "See [[Old]] and [[Old.md|옛 이름]].\n"})

    body = client.post("/pages/Old.md/move", json={"to": "New.md", "rewrite_links": True}).json()

    assert body["rewritten"] == ["Hub.md"]
    assert client.get("/pages/Hub.md").json()["content"] == "See [[New]] and [[New.md|옛 이름]].\n"


def test_move_endpoint_onto_an_existing_page_is_409_not_412(client):
    """409 is a conflict the server found on its own; 412 is reserved for a
    client precondition that turned out false (see errors.py)."""
    client.put("/pages/Source.md", json={"content": "a\n"})
    client.put("/pages/Taken.md", json={"content": "b\n"})

    response = client.post("/pages/Source.md/move", json={"to": "Taken.md"})

    assert response.status_code == 409
    assert client.get("/pages/Taken.md").json()["content"] == "b\n"
    assert client.get("/pages/Source.md").status_code == 200, "a refused move moves nothing"


def test_move_endpoint_onto_a_deleted_pages_path_is_409_and_says_why(client):
    """The dangerous case: `GET` 404s there, so the name looks free."""
    client.put("/pages/Source.md", json={"content": "a\n"})
    client.put("/pages/Gone.md", json={"content": "the deleted page\n"})
    client.delete("/pages/Gone.md", headers={"If-Match": '"1.0"'})
    assert client.get("/pages/Gone.md").status_code == 404

    response = client.post("/pages/Source.md/move", json={"to": "Gone.md"})

    assert response.status_code == 409
    assert "deleted page" in response.json()["detail"]
    assert client.get("/pages/Gone.md/versions/1.0").json()["content"] == "the deleted page\n"


def test_move_endpoint_honours_if_match_on_the_source(client):
    client.put("/pages/Page.md", json={"content": "v1\n"})

    stale = client.post("/pages/Page.md/move", json={"to": "X.md"}, headers={"If-Match": '"9.9"'})
    assert stale.status_code == 412
    assert client.get("/pages/Page.md").status_code == 200

    assert client.post("/pages/Page.md/move", json={"to": "X.md"}, headers={"If-Match": '"1.0"'}).status_code == 200


def test_move_endpoint_of_a_missing_page_is_404(client):
    assert client.post("/pages/Nothing.md/move", json={"to": "Somewhere.md"}).status_code == 404


def test_move_endpoint_needs_no_precondition_by_default(client):
    """WIKI_REQUIRE_WRITE_PRECONDITIONS guards against silently discarding
    content a caller never read. A move discards nothing -- it refuses
    rather than overwrite -- so requiring one here would protect nothing."""
    client.put("/pages/Page.md", json={"content": "x\n"})

    assert client.post("/pages/Page.md/move", json={"to": "Moved.md"}).status_code == 200


def test_move_route_is_declared_before_the_catch_all_page_route(client):
    """Regression guard for a real bug this route shipped with for about a
    minute: `/pages/{path:path}` uses a GREEDY path converter, so it also
    matches `/pages/Page.md/move` (with `path="Page.md/move"`). Starlette
    takes the first route whose PATH matches and then rejects the method,
    so declaring the move route after it produced a flat 405 for every
    move -- the route existed, was correct, and was unreachable.

    Asserted on the router's own ordering rather than only through a
    request, so a future sub-path route added at the bottom of the file
    fails HERE, with this explanation, instead of as a puzzling 405.
    """
    from moziwiki.routers.pages import router  # noqa: PLC0415

    paths = [route.path for route in router.routes]
    assert paths.index("/pages/{path:path}/move") < paths.index("/pages/{path:path}")
    # and the behaviour that ordering exists for
    client.put("/pages/P.md", json={"content": "x\n"})
    assert client.post("/pages/P.md/move", json={"to": "Q.md"}).status_code == 200


# -- the backlinks panel: the wiki-wide scan happens only when it is asked for --
#
# `view_page()` used to call `storage.get_backlinks(path)` on every page view,
# to fill this rail panel. Measured on the real 113-page vault (round 56,
# min-of-9), that one call was 80.6-96.7% of the route's wall clock: 287.2 ->
# 55.6 ms on the largest page, 364.8 -> 20.1 ms on the median one, and 297.0 ->
# 9.8 ms on a page whose body is EMPTY. See docs/SPEC.md §4.1 for the curve and
# the page-count trigger, and `view_page()`'s own comment on the call.
#
# These guards assert the PROPERTY -- "not computed unless asked for", "the two
# ways of asking agree", "it still works with scripting off" -- rather than any
# byte of markup or count of calls, so they survive the panel being restyled.


def _panel(html: str) -> str:
    """The `<details class="backlinks-panel">…</details>` slice of a page view."""
    assert '<details class="backlinks-panel"' in html, html[-2000:]
    return (
        '<details class="backlinks-panel"'
        + html.split('<details class="backlinks-panel"', 1)[1].split("</details>", 1)[0]
    )


def test_the_page_view_does_not_scan_the_wiki_for_backlinks(client, monkeypatch):
    """The one that matters. An ordinary page view must not call
    `get_backlinks()` at all -- not "call it and cache it", not "call it and
    render it lazily". The cost IS the call, so the only fix that moves it is
    not making it.

    Asserted by making the method fatal rather than by counting calls: a count
    passes just as well if the call moved somewhere else on the same request.
    """
    client.put("/pages/target.md", json={"content": "hi\n"})
    client.put("/pages/source.md", json={"content": "See [[target]].\n"})

    def _never(self, path):
        raise AssertionError(f"view_page scanned the wiki for backlinks of {path!r}")

    monkeypatch.setattr(LocalFileStorage, "get_backlinks", _never)

    resp = client.get("/wiki/target.md")
    assert resp.status_code == 200
    # And the panel is still on the page -- the fix is "computed on demand",
    # not "removed".
    assert "Backlinks" in _panel(resp.text)


def test_the_backlinks_panel_still_works_without_javascript(client):
    """docs/SPEC.md's no-JS principle: every navigation surface in this app
    keeps working with scripting off. The fallback is a LINK back to this same
    screen (`?backlinks=1`), not the JSON endpoint -- a reader cannot use a
    `list[str]`.

    The href is parsed out of the markup rather than hardcoded here, because
    the escaping of `?`/`&`/`#` in an attribute is the template's business and
    a literal would pin the wrong thing.
    """
    client.put("/pages/target.md", json={"content": "hi\n"})
    client.put("/pages/source.md", json={"content": "See [[target]].\n"})

    panel = _panel(client.get("/wiki/target.md").text)
    noscript = panel.split("<noscript>", 1)[1].split("</noscript>", 1)[0]
    href = re.search(r'href="([^"]+)"', noscript).group(1)
    # Unescape the attribute the way a browser would before following it.
    followed = client.get(re.sub(r"&(amp|#38);", "&", href))

    assert followed.status_code == 200
    opened = _panel(followed.text)
    assert '<a href="/wiki/source">' in opened
    # ...and the panel the reader lands on is OPEN, or the extra navigation
    # bought them a fold they have to click anyway.
    assert opened.startswith('<details class="backlinks-panel" id="backlinks-panel" open>')


def test_the_no_js_backlinks_panel_agrees_with_the_json_endpoint(client):
    """The two ways to ask for the same fact must answer the same set.

    Compared as SETS of page paths pulled back out of the hrefs, not as href
    strings: the server builds one with `quote()` and backlinks.js builds the
    other with `encodeURIComponent`, and those two disagree on `!'()*` -- a
    byte comparison would be pinning a difference that does not matter to
    either the route or the reader.
    """
    client.put("/pages/target.md", json={"content": "hi\n"})
    for name in ("plain", "needs (parens)", "d'apostrophe", "한글"):
        client.put(f"/pages/{quote(name)}.md", json={"content": "See [[target]].\n"})
    client.put("/pages/unrelated.md", json={"content": "nothing here\n"})

    panel = _panel(client.get("/wiki/target.md?backlinks=1").text)
    from_panel = {unquote(href[len("/wiki/") :]) + ".md" for href in re.findall(r'<a href="(/wiki/[^"]+)">', panel)}
    from_json = set(client.get("/pages/target.md/backlinks").json())

    assert from_panel == from_json
    assert "unrelated.md" not in from_panel  # the sets agree on something


def test_a_page_with_no_backlinks_still_says_so_when_the_panel_is_asked_for(client):
    """`None` (not computed) and `[]` (computed, genuinely empty) are different
    facts and the template must not collapse them. If it did, every reader of
    every page would be told the page has no backlinks.

    The empty state itself is the rule this app already follows on every other
    list surface -- see
    `test_graph_page_fallback_sections_can_be_hidden_as_a_whole_when_empty` on
    why a heading followed by silence is the defect.
    """
    client.put("/pages/lonely.md", json={"content": "nobody links here\n"})

    unasked = _panel(client.get("/wiki/lonely.md").text)
    assert "No backlinks." not in unasked

    asked = _panel(client.get("/wiki/lonely.md?backlinks=1").text)
    assert "No backlinks." in asked
    assert "<a href=" not in asked


@pytest.mark.parametrize("query", ["backlinks", "backlinks=", "backlinks=1", "backlinks=yes-please"])
def test_asking_for_the_backlinks_panel_never_answers_raw_json(client, query):
    """The parameter is `str | None`, not `bool`, and this is why.

    A declared `bool` is validated by FastAPI/Pydantic BEFORE the route body
    runs, so a valueless `?backlinks` -- the spelling a human types -- comes
    back as the app-wide handler's bare JSON 422: no shell, no sidebar, no
    navigation, on the most-hit HTML route in the app. Round 18 shipped exactly
    that with `depth`. Verified directly on a scratch copy: spelled `bool`,
    three of the four cases below fail -- every spelling except the one
    (`?backlinks=1`) that happens to look like a boolean to Pydantic.

    Presence is the signal; the value is ignored rather than refused.
    """
    client.put("/pages/hello.md", json={"content": "hi\n"})

    resp = client.get(f"/wiki/hello.md?{query}")

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in resp.text
    assert "No backlinks." in _panel(resp.text)


def test_the_backlinks_panel_id_cannot_collide_with_a_heading_on_the_page(client):
    """`id="backlinks-panel"`, registered in `render.RESERVED_STRUCTURAL_IDS`.

    A page whose body carries `### Backlinks panel` slugifies to exactly
    "backlinks-panel"; the rail wrapper comes first in document order, so
    without the reservation `#backlinks-panel` -- the anchor the no-JS link
    itself uses -- resolves to the rail and the heading loses its own anchor.
    Reproduced with the unreserved `id="backlinks"` spelling, which is why the
    panel is not called that.

    Asserted as "no id repeats anywhere in the document", not as
    `"backlinks-panel" in ids`: the heading's own slug WOULD satisfy the weak
    form, so it passes for the wrong reason.
    """
    client.put(
        "/pages/collide.md",
        json={"content": "## Backlinks\n\ntext\n\n### Backlinks panel\n\nmore\n"},
    )

    html = client.get("/wiki/collide.md").text
    ids = re.findall(r'\sid="([^"]*)"', html)

    assert len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
    assert ids.count("backlinks-panel") == 1


def test_the_backlinks_script_fetches_only_when_the_panel_is_opened(client):
    """The cost must actually MOVE, not merely be deferred by one tick.

    A script that fetches on load, or on DOMContentLoaded, hands the reader the
    same wiki-wide scan a moment later and calls it a fix. So the `fetch(` must
    live inside the `toggle` handler, and nowhere before it.

    Read off the shipped source rather than a copy, so it fails if the file and
    the template drift apart.
    """
    from moziwiki import templating  # noqa: PLC0415

    source = templating._BACKLINKS_JS
    assert 'addEventListener("toggle"' in source
    before, after = source.split('addEventListener("toggle"', 1)
    assert "fetch(" not in before, before
    assert "fetch(" in after
    # `toggle` fires on CLOSE too, and for a panel parsed already-open.
    assert "if (!details.open || started) return;" in after
    # And it is really the file the page ships.
    client.put("/pages/hello.md", json={"content": "hi\n"})
    assert source in client.get("/wiki/hello.md").text


def test_the_page_view_survives_a_storage_failure_in_the_backlinks_panel(client, monkeypatch):
    """A deliberate behaviour change, recorded in docs/SPEC.md §4.1.

    A permission blip on ONE other page mid-scan used to fail the ARTICLE,
    because `get_backlinks()` ran on every view. Now the article is unaffected
    and only a view that asked for the panel fails -- the right trade for a
    secondary rail panel. The failing case still gets the styled HTML shell,
    not the app-wide raw JSON.
    """
    client.put("/pages/hello.md", json={"content": "hi\n"})

    def _raise(self, path):
        raise StorageAccessError("cannot read some other page")

    monkeypatch.setattr(LocalFileStorage, "get_backlinks", _raise)

    plain = client.get("/wiki/hello.md")
    assert plain.status_code == 200
    assert "hi" in plain.text

    asked = client.get("/wiki/hello.md?backlinks=1")
    assert asked.status_code == 500
    assert asked.headers["content-type"].startswith("text/html")
    assert '<div class="shell-layout' in asked.text


def test_page_addresses_and_lists_leave_out_md(client):
    client.put("/pages/notes/Decision-Log.md", json={"content": "text\n"})

    listing = client.get("/wiki").text
    assert '<a href="/wiki/notes/Decision-Log">notes/Decision-Log</a>' in listing
    for url in ("", "/edit", "/history", "?action=recall&rev=1.0", "?action=raw&rev=1.0"):
        screen = client.get(f"/wiki/notes/Decision-Log{url}", follow_redirects=False)
        assert screen.status_code == 200, url
        assert "Decision-Log.md<" not in screen.text, url


def test_an_address_with_md_leads_to_the_short_one(client):
    client.put("/pages/한글.md", json={"content": "text\n"})
    old = client.get("/wiki/한글.md?backlinks=1", follow_redirects=False)
    assert (old.status_code, old.headers["location"]) == (307, f"/wiki/{quote('한글')}?backlinks=1")


def test_a_page_named_like_a_screen_stays_reachable(client):
    client.put("/pages/a.md", json={"content": "the page a\n"})
    client.put("/pages/a/edit.md", json={"content": "not an editor\n"})
    href = re.search(r'href="([^"]*)">a/edit</a>', client.get("/wiki").text)[1]
    assert "not an editor" in client.get(href).text
    assert "<textarea" in client.get("/wiki/a/edit").text


def test_page_scripts_build_the_address_the_server_does():
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    paths = ["a.md", "dir/한글 이름.md", "a/edit.md", "a/versions/1.0.md", "x.md.md", "Weird.MD", "edit.md"]
    script = (
        f"const WIKI_PAGE_URL_KEEPS_MD = {json.dumps(markup.PAGE_URL_KEEPS_MD)};\n"
        + (templating.TEMPLATE_DIR / "js" / "page_url.js").read_text()
        + f"console.log(JSON.stringify({json.dumps(paths)}.map(wikiPageUrl)));"
    )
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout  # noqa: S603
    assert json.loads(out) == [page_url(p) for p in paths]
