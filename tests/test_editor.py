"""The markdown editing surface: `POST /preview` and the edit screen.

The feature's whole premise is one property -- **the preview is the page** --
so that is what most of this file pins. An editor that renders markdown in the
browser would have been less code and a fifth of the requests; it was rejected
because no client-side renderer knows this vault's wikilinks, transclusion,
callouts, block refs or tags, and would therefore show an author a document
that is not the one they are about to save. That argument is only worth
anything if the two really do agree, and nothing but a test can say so.
"""

import contextlib
import re

import pytest

_ARTICLE = re.compile(r'<article id="page-content">(.*)</article>', re.DOTALL)


def _test_settings(client):
    """The settings the `client` fixture actually installed, not `get_settings()`.

    Calling `get_settings()` directly BYPASSES `app.dependency_overrides` and
    returns the process's real configuration -- whose `root` is `./wiki_data`,
    the developer's own vault. A test that then re-overrides the dependency
    with a copy of THAT is a test that writes into it: this happened while
    the upload tests below were being written, and it left a `Note.md` and
    its `.srcs` history in a real repository. Reading the installed override
    is the only way to ask "what storage is THIS test using".

    `tests/conftest.py::_the_suite_must_not_touch_the_real_vault` is the
    tripwire that now catches the same mistake made another way.
    """
    from wiki_api.config import get_settings

    return client.app.dependency_overrides[get_settings]()


@contextlib.contextmanager
def _settings_patched(client, **changes):
    """Swaps in modified settings for the duration, then RESTORES the
    fixture's override rather than popping it -- popping leaves the app
    pointed at the real vault for whatever runs next inside the same test."""
    from wiki_api.config import get_settings

    original = client.app.dependency_overrides[get_settings]
    patched = _test_settings(client).model_copy(update=changes)
    client.app.dependency_overrides[get_settings] = lambda: patched
    try:
        yield patched
    finally:
        client.app.dependency_overrides[get_settings] = original


def _rendered_article(html: str) -> str:
    match = _ARTICLE.search(html)
    assert match, "the page view did not render an article"
    return match.group(1)


# -- the preview is the page ---------------------------------------------------


# One case per syntax family this vault has and an off-the-shelf renderer does
# not: a wikilink that resolves, one that does not, a transclusion, a callout,
# a tag, a footnote, a table, and math. Parametrized rather than concatenated
# so a failure names the syntax that broke.
@pytest.mark.parametrize(
    ("label", "markdown"),
    [
        ("resolved wikilink", "See [[Target]] for more.\n"),
        ("unresolved wikilink", "See [[No Such Page]] for more.\n"),
        ("aliased wikilink", "See [[The Other Name]].\n"),
        ("heading anchor", "See [[Target#Section]].\n"),
        ("transclusion", "![[Target]]\n"),
        ("section transclusion", "![[Target#Section]]\n"),
        ("callout", "> [!warning] Careful\n> body text\n"),
        ("tag", "Filed under #project/alpha here.\n"),
        ("footnote", "Text with a note.[^1]\n\n[^1]: The note.\n"),
        ("table", "| a | b |\n| --- | --- |\n| 1 | 2 |\n"),
        ("math", "Inline $x^2$ and display:\n\n$$\\int_0^1 x\\,dx$$\n"),
        ("task list", "- [ ] undone\n- [x] done\n"),
        ("mermaid", "```mermaid\nflowchart TD\n  A --> B\n```\n"),
        ("code fence", "```python\nprint('hi')\n```\n"),
        ("heading ids", "# One\n\n## Two\n\n## Two\n"),
    ],
)
def test_the_preview_renders_byte_identically_to_the_page_view(client, label, markdown):
    client.put(
        "/pages/Target.md",
        json={"content": "---\naliases:\n  - The Other Name\n---\n\n# Target\n\nlead\n\n## Section\n\ndeep\n"},
    )
    client.put("/pages/Draft.md", json={"content": markdown})

    page = _rendered_article(client.get("/wiki/Draft.md").text)
    previewed = client.post("/preview", json={"content": markdown, "path": "Draft.md"}).json()["html"]

    assert previewed == page, label


def test_the_preview_renders_content_that_was_never_saved(client):
    """The reason this is a POST with a body: at the moment it matters, the
    document exists only in a textarea."""
    client.put("/pages/Target.md", json={"content": "# Target\n"})

    resp = client.post("/preview", json={"content": "A link to [[Target]].\n", "path": "Unsaved.md"})

    assert resp.status_code == 200
    assert '<a class="wikilink" href="/wiki/Target.md">Target</a>' in resp.json()["html"]
    # And nothing was written by asking.
    assert client.get("/pages/Unsaved.md").status_code == 404


def test_the_preview_path_is_what_makes_a_same_note_anchor_resolve(client):
    """`![[#Heading]]` slices out of the document being edited, so the body
    the editor sends is the body it has to read -- not the saved page's."""
    body = "# Draft\n\n![[#Later]]\n\n## Later\n\nthe section body\n"

    with_path = client.post("/preview", json={"content": body, "path": "Draft.md"}).json()["html"]

    assert "the section body" in with_path


def test_the_preview_needs_no_path_at_all(client):
    """A draft with no home yet is the case the default exists for."""
    resp = client.post("/preview", json={"content": "# Just a draft\n"})

    assert resp.status_code == 200
    assert "<h1" in resp.json()["html"]


# -- the trust boundary --------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        "<img src=x onerror=alert(1)>",
        "<script>alert(1)</script>",
        '<a href="javascript:alert(1)">click</a>',
        "<iframe src=//evil></iframe>",
        "<svg onload=alert(1)>",
    ],
)
def test_raw_html_in_the_draft_comes_back_escaped(client, payload):
    """editor.js assigns this string to `innerHTML`, and the argument that
    makes that safe is `escape=True` in `build_markdown` -- the same argument
    `view_page.html` makes when it renders `content_html` unescaped.

    If this ever fails, the page view is the more serious half: it faces
    anonymous readers, and this endpoint faces the author who typed it.
    """
    html = client.post("/preview", json={"content": payload + "\n"}).json()["html"]

    assert payload not in html
    assert "&lt;" in html


def test_a_page_path_that_closes_the_script_block_cannot_break_out_of_the_editor(client):
    """`json_for_script` on the completion lists, not just on `path`.

    Every string in `WIKI_PAGE_PATHS` is a filename out of the vault, and a
    vault is written to by Obsidian, by importers and by an unauthenticated
    PUT alike -- so ONE hostile page name would otherwise close the inline
    script block on every OTHER page's edit screen. This is the same bug
    `json_for_script` was written for (a page path containing
    `</script><img src=x onerror=...>`), reached through a new door: the
    lists are the first non-scalar values that helper carries.
    """
    hostile = "</script><img src=x onerror=alert(1)>.md"
    assert client.put(f"/pages/{hostile}", json={"content": "hi\n"}).status_code == 201
    client.put("/pages/Innocent.md", json={"content": "hi\n"})

    served = client.get("/wiki/Innocent.md/edit").text

    # The hostile page IS offered for completion -- it is a real page, and
    # hiding it would be a different bug -- but only as an inert escape.
    assert "\\u003c/script\\u003e" in served
    assert "</script><img" not in served


# -- the client-side asset flags -----------------------------------------------


def test_the_preview_reports_which_client_side_assets_its_html_needs(client):
    plain = client.post("/preview", json={"content": "just words\n"}).json()
    assert (plain["needs_katex"], plain["needs_mermaid"], plain["needs_office"]) == (False, False, False)

    math = client.post("/preview", json={"content": "$x^2$\n"}).json()
    assert math["needs_katex"] and not math["needs_mermaid"]

    diagram = client.post("/preview", json={"content": "```mermaid\nflowchart TD\n A-->B\n```\n"}).json()
    assert diagram["needs_mermaid"] and not diagram["needs_katex"]


def test_an_office_embed_in_the_draft_sets_needs_office(client, tmp_path):
    """The chip is what the flag detects, so the attachment has to exist --
    an unresolved `![[report.xlsx]]` renders as a notice, not as a chip."""
    attachments = tmp_path / "wiki" / "attachments"
    attachments.mkdir(parents=True, exist_ok=True)
    (attachments / "report.xlsx").write_bytes(b"PK\x03\x04not-a-real-workbook")

    flagged = client.post("/preview", json={"content": "![[report.xlsx]]\n"}).json()

    assert flagged["needs_office"] is True


def test_prose_that_spells_a_marker_does_not_set_its_flag(client):
    """The same non-spoofability the page view's own marker tests pin: each
    flag is an exact opening tag this renderer emits, and `escape=True`
    escapes the `"` on every text-bearing path, so page content cannot spell
    one."""
    spoof = 'Talking about <pre class="mermaid"> in prose.\n\n```html\n<pre class="mermaid">\n```\n'

    assert client.post("/preview", json={"content": spoof}).json()["needs_mermaid"] is False


# -- bounds --------------------------------------------------------------------


def test_the_preview_cap_is_lower_than_the_write_cap(client):
    """This route shipped sharing `PUT`'s 20 MB cap on an argument about the
    REQUEST -- "the editor previews what it is about to save" -- while the
    cost lives in the RESPONSE, and the two are nothing alike: `check_links`
    answers with a bounded list of names, this answers with a document that
    grows with the body.

    Measured before the fix, worst realistic shape, at the write cap: **23.5 s
    of CPU, a 310 MB response and 2.8 GB of peak RSS** for one unauthenticated
    request, in the single process that serves every reader. At 1 MB the same
    shape is 1.2 s / 15.5 MB / 171 MB.

    Both halves are asserted, because a cap that is merely *some* number
    below the other one is not the property: the preview must refuse what it
    cannot afford, and the page must still SAVE afterwards. An author whose
    page outgrows the preview loses the preview, not the page.
    """
    from wiki_api.schemas import _MAX_CONTENT_BYTES, _MAX_PREVIEW_BYTES

    assert _MAX_PREVIEW_BYTES < _MAX_CONTENT_BYTES

    over = "x" * (_MAX_PREVIEW_BYTES + 1)
    refused = client.post("/preview", json={"content": over})
    assert refused.status_code == 422
    # And it says which surface refused, so the editor can tell the author
    # the difference between "too big to preview" and "too big to keep".
    assert "preview" in refused.text

    assert client.put("/pages/Big.md", json={"content": over}).status_code == 201
    assert client.post("/preview", json={"content": "y" * _MAX_PREVIEW_BYTES}).status_code == 200


def test_the_rendered_html_can_be_many_times_the_markdown_that_made_it(client):
    """The measurement the cap is chosen from, kept in the suite so the
    ratio is a fact something checks rather than a number in a comment.

    An unresolved `[[wikilink]]` was the densest of seven shapes tried (a
    `#tag` and a task item were close): six bytes of markdown become an
    anchor with a class, an href and a title. The assertion is deliberately
    far below the 15.5x measured -- what must not silently become false is
    that the output is a MULTIPLE of the input, not that it is any particular
    multiple.
    """
    body = "[[g]]\n" * 20_000

    html = client.post("/preview", json={"content": body}).json()["html"]

    assert len(html) > len(body) * 5, len(html) / len(body)


# -- the edit screen -----------------------------------------------------------


def test_the_edit_screen_ships_the_editor_and_its_completion_data(client):
    client.put("/pages/folder/Note.md", json={"content": "# Note\n"})
    client.put("/pages/Other.md", json={"content": "# Other\n"})

    served = client.get("/wiki/folder/Note.md/edit").text

    assert "const WIKI_PAGE_PATHS =" in served
    assert '"folder/Note.md"' in served
    assert '"Other.md"' in served
    assert 'id="wiki-complete"' in served
    assert 'class="editor-toolbar"' in served
    assert 'id="page-content"' in served


def test_the_edit_screen_still_has_a_plain_textarea_holding_the_source(client):
    """Named explicitly, because it is a decision and not an accident: the
    toolbar, the completion list and the preview all read and write
    `textarea.value`, which is what keeps round 44's leading-newline rule and
    edit_save.js's RFC 7232 conditional write true without restating either."""
    client.put("/pages/Note.md", json={"content": "# Note\n"})

    served = client.get("/wiki/Note.md/edit").text

    assert '<textarea id="wiki-editor"' in served
    assert "saveWikiPage()" in served


def test_the_edit_screen_gates_the_office_assets_on_the_whole_vault(client, tmp_path):
    """Not on the content the editor opened with, which was this feature's
    first answer and left a hole: the assets are inlined into the response,
    so an author who types a NEW `![[report.xlsx]]` got a chip that rendered,
    resolved, and did nothing when clicked until they saved and reloaded.

    Asking about the vault closes it rather than merely widening it. A chip
    is only ever emitted for an attachment that EXISTS -- the test below
    pins both directions -- so on the backend that ships, "this vault holds
    an Office attachment" IS the condition under which this screen can ever
    display one.
    """
    from wiki_api import templating

    client.put("/pages/Plain.md", json={"content": "no attachment here\n"})
    before = client.get("/wiki/Plain.md/edit").text
    assert 'id="office-preview"' not in before
    assert "const WIKI_OFFICE_READY = false" in before

    attachments = tmp_path / "wiki" / "attachments"
    attachments.mkdir(parents=True, exist_ok=True)
    (attachments / "report.xlsx").write_bytes(b"PK\x03\x04not-a-real-workbook")

    # The SAME page, whose own content still names no attachment.
    after = client.get("/wiki/Plain.md/edit").text
    assert 'id="office-preview"' in after
    assert "const WIKI_OFFICE_READY = true" in after

    # The gate is worth having only because of what it withholds -- these two
    # assets are the largest thing this app inlines that is not a vendored
    # bundle. Read off the files themselves, never restated as a number.
    saved = len(templating._OFFICE_CSS) + len(templating._OFFICE_PREVIEW_JS)
    assert len(after) - len(before) >= saved


def test_only_an_attachment_that_exists_renders_a_chip(client, tmp_path):
    """The premise the gate above rests on, pinned in both directions --
    without it, "the vault holds one" would be a guess about when a chip can
    appear rather than the condition for it."""
    missing = client.post("/preview", json={"content": "![[report.xlsx]]\n"}).json()
    assert missing["needs_office"] is False
    assert "No such attachment" in missing["html"]

    attachments = tmp_path / "wiki" / "attachments"
    attachments.mkdir(parents=True, exist_ok=True)
    (attachments / "report.xlsx").write_bytes(b"PK\x03\x04not-a-real-workbook")

    present = client.post("/preview", json={"content": "![[report.xlsx]]\n"}).json()
    assert present["needs_office"] is True


def test_a_backend_that_cannot_list_attachments_is_the_one_case_the_gate_misses():
    """And it is named rather than rounded away. `asset_paths()` answers None
    -- not an empty list -- when a backend cannot enumerate attachments, and
    the renderer's documented degrade for that embeds the target VERBATIM,
    chip and all. So the vault-wide gate is necessary and sufficient for
    `LocalFileStorage` and merely necessary in general.

    `POST /preview`'s `needs_office` is what covers the difference: the
    editor compares it against `WIKI_OFFICE_READY` and says so when they
    disagree. This pins the asymmetry the comment in `edit_page_view` claims,
    because that claim is the reason the editor still carries that branch.
    """
    from wiki_api import render

    verbatim = render.render_page_html("![[report.xlsx]]\n", ["Note.md"], asset_paths=None)
    enumerated = render.render_page_html("![[report.xlsx]]\n", ["Note.md"], asset_paths=[])

    assert render.OFFICE_ATTACHMENT_MARKER in verbatim
    assert render.OFFICE_ATTACHMENT_MARKER not in enumerated


def test_the_edit_screen_carries_katex_unconditionally(client):
    """Unlike `view_page`, which gates it: the gate needs an answer at
    response time and an editor has none -- the author can type `$x^2$` at
    any moment. Pinned so the asymmetry stays deliberate."""
    client.put("/pages/Plain.md", json={"content": "no math here\n"})

    served = client.get("/wiki/Plain.md/edit").text

    assert "katex.min.js" in served
    assert "integrity=" in served
    # Still gated on the READ path, which is the one that matters.
    assert "katex.min.js" not in client.get("/wiki/Plain.md").text


def test_the_edit_screen_does_not_ship_the_mermaid_bundle(client):
    """3.5 MB, and the editor fetches it from `/static/vendor/` only once a
    preview actually contains a diagram. The inline init script rides along
    (it is inert until called), the bundle does not."""
    client.put("/pages/Diagram.md", json={"content": "```mermaid\nflowchart TD\n A-->B\n```\n"})

    served = client.get("/wiki/Diagram.md/edit").text

    # The TAG, not the URL: editor.js necessarily carries that path as a
    # string, since injecting the tag is the whole mechanism. What must not
    # be here is a tag the browser acts on at load. Asserting the bare URL
    # was this test's own first version, and it failed on the fix.
    assert 'src="/static/vendor/mermaid.min.js"' not in served
    assert "wikiRenderMermaid" in served
    # The page view, which does gate it, still ships it.
    assert 'src="/static/vendor/mermaid.min.js"' in client.get("/wiki/Diagram.md").text


def test_a_page_with_no_pages_around_it_still_opens_the_editor(client):
    """The completion lists degrade to empty rather than failing the screen."""
    resp = client.get("/wiki/brand-new.md/edit")

    assert resp.status_code == 200
    assert "const WIKI_PAGE_PATHS = []" in resp.text
    assert "const WIKI_ASSET_PATHS = []" in resp.text


# -- one live-verified regression, pinned at the only place Python can see it --


def test_arrowing_through_the_completion_list_does_not_reset_the_highlight():
    """A bug this feature shipped and Playwright caught before it landed.

    `keyup` reopened the completion list on any arrow key, so that the list
    would follow a caret moved with Left/Right. But ArrowUp/ArrowDown while
    the list is OPEN move the selection, not the caret -- `handleCompletionKey`
    calls `preventDefault` on them -- and reopening rebuilt the list and reset
    the highlight to row 0. Measured live against the real vault: on a
    four-row list for `[[Agent-Err`, Down then Enter inserted
    `Agent-Error-Handling` (row 0) every time instead of
    `Agent-Error-Handling-en`. After the guard, the same keystrokes insert
    row 1 and the preview resolves it to `linkbrain/en/Agent-Error-Handling-en.md`.

    Asserted against the script's SOURCE, which is what a test running under
    pytest can see -- the behaviour itself needs a browser, and this repo's
    convention (see the Playwright notes throughout tests/test_wiki_views.py)
    is that the live verification is recorded and the shape is pinned. What
    it pins is narrow on purpose: that the keyup path asks whether the list
    is open before it reopens it.
    """
    from wiki_api import templating

    source = templating._EDITOR_JS
    keyup = source.split('addEventListener("keyup"', 1)
    assert len(keyup) == 2, "editor.js no longer has a keyup handler"
    body = keyup[1].split("});", 1)[0]

    assert "completionOpen()" in body, "the keyup handler reopens the list without asking if it is already open"
    assert "ArrowUp" in body and "ArrowDown" in body


# -- attachment upload ---------------------------------------------------------

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


def _upload(client, name, data=PNG, content_type="image/png"):
    return client.post("/assets", files={"file": (name, data, content_type)})


def test_an_upload_lands_under_attachments_and_says_how_to_embed_it(client):
    """`POST /assets` reverses docs/SPEC.md §4.10 D11 -- see
    `Settings.allow_upload` for the argument. The response carries the embed
    rather than leaving the caller to build it, because the shortest form
    that RESOLVES is not a property of the filename."""
    resp = _upload(client, "diagram.png")

    assert resp.status_code == 201
    body = resp.json()
    assert body["path"] == "attachments/diagram.png"
    assert body["embed"] == "![[diagram.png]]"
    assert body["renamed"] is False

    # Immediately servable and immediately embeddable -- there is no index to
    # rebuild (docs/SPEC.md §4.1).
    assert client.get("/assets/attachments/diagram.png").status_code == 200
    embedded = client.post("/preview", json={"content": "![[diagram.png]]\n"}).json()["html"]
    assert 'src="/assets/attachments/diagram.png"' in embedded
    assert 'class="wiki-embed-image"' in embedded


def test_an_upload_never_overwrites(client):
    """The property this feature is built around, and the reason it is not
    negotiable: attachments have NO version history (§4.10 D10 -- SimpleRCS
    stores text deltas and only looks at `.md`), so writing over `report.png`
    destroys it outright. The only trace would be the §9.5 git snapshot, at
    15-minute granularity.

    A page write can afford last-write-wins because a page can be recovered.
    This cannot, so the collision is renamed the way Obsidian renames it --
    and the caller is TOLD, because the file they may have meant to replace
    is still the one every existing `![[report.png]]` points at.
    """
    first = _upload(client, "report.png", b"original-bytes" + PNG)
    second = _upload(client, "report.png", b"different-bytes" + PNG)
    third = _upload(client, "report.png", b"third-bytes" + PNG)

    assert [r.json()["path"] for r in (first, second, third)] == [
        "attachments/report.png",
        "attachments/report-1.png",
        "attachments/report-2.png",
    ]
    assert second.json()["renamed"] is True
    # The original is untouched, which is the whole assertion.
    assert client.get("/assets/attachments/report.png").content.startswith(b"original-bytes")


def test_an_upload_whose_basename_is_now_ambiguous_gets_the_full_path(client, tmp_path):
    """`render.py` resolves embeds by path suffix, and D4 refuses to CHOOSE
    between two attachments sharing a basename -- it reports a broken embed
    instead. So handing back `![[logo.png]]` when two exist would hand the
    caller markdown that renders as an error."""
    nested = tmp_path / "wiki" / "img"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "logo.png").write_bytes(PNG)

    body = _upload(client, "logo.png").json()

    assert body["path"] == "attachments/logo.png"
    assert body["embed"] == "![[attachments/logo.png]]"


@pytest.mark.parametrize(
    "name",
    ["../escape.png", "../../etc/passwd.png", "sub/dir.png", "sub\\dir.png", ".", "..", ""],
)
def test_an_upload_cannot_choose_where_it_lands(client, name, tmp_path):
    """The destination is `store_asset`'s to decide, not the uploader's: a
    filename that can name a directory is a filename that can name someone
    else's directory. Multipart filenames come off the wire, so both
    separators are refused, not just the platform's.

    The assertion is "refused, and nothing appeared anywhere", not a
    particular status: `.` and `..` are turned away by the EXTENSION check
    first (415) and the rest by the path check (422), which is an ordering
    detail of two guards that both hold. Pinning the code would pin the order
    and say nothing more about safety -- and this test's first version did
    exactly that and failed on a `.` for no reason worth having.
    """
    resp = _upload(client, name)

    assert resp.status_code in (415, 422), resp.text
    root = tmp_path / "wiki"
    escaped = [p for p in tmp_path.rglob("*") if p.is_file() and root not in p.parents and p != root]
    assert escaped == [], escaped
    attachments = root / "attachments"
    assert not attachments.exists() or list(attachments.iterdir()) == []


def test_the_upload_allowlist_is_the_serving_allowlist(client):
    """Not a list of its own. Accepting a `.zip` would put a permanent 404 in
    the vault -- the file stored and no route ever serving it -- and D5's
    amendment is explicit that "can this app show it" is the test.

    Checked against the same OBJECT's contents rather than a copied literal,
    which is the discipline §4.8 established for exactly this pair.
    """
    from wiki_api.render import EMBEDDABLE_EXTENSIONS

    refused = _upload(client, "bundle.zip", b"PK\x03\x04", "application/zip")
    assert refused.status_code == 415
    # The message names what IS accepted -- "unsupported file type" sends the
    # reader to the source to find out.
    for extension in EMBEDDABLE_EXTENSIONS:
        assert extension in refused.json()["detail"]

    for extension in sorted(EMBEDDABLE_EXTENSIONS):
        assert _upload(client, f"ok{extension}").status_code == 201, extension


def test_an_upload_over_the_cap_is_refused_and_stores_nothing(client, tmp_path):
    cap = _test_settings(client).max_upload_bytes

    resp = _upload(client, "huge.png", b"\0" * (cap + 1))

    assert resp.status_code == 413
    assert not (tmp_path / "wiki" / "attachments" / "huge.png").exists()
    # And the size just under it is fine, so the bound is the bound.
    assert _upload(client, "large.png", b"\0" * cap).status_code == 201


def test_uploads_can_be_switched_off_for_a_deployment(client, tmp_path):
    """D11's reasoning survives as this switch: this HTTP surface has no
    authentication, so a deployment whose port is reachable by anyone the
    vault is not meant to be writable by turns it off and the route is gone.

    403 rather than 404 -- the route exists and the refusal is policy, which
    is what an operator needs to see in a log.
    """
    with _settings_patched(client, allow_upload=False):
        assert _upload(client, "blocked.png").status_code == 403
        assert not (tmp_path / "wiki" / "attachments").exists()
        # And the editor stops OFFERING the affordance, rather than offering
        # one that fails: a button that always 403s tells the author the wiki
        # can do something it has been configured not to do.
        client.put("/pages/Note.md", json={"content": "# Note\n"})
        served = client.get("/wiki/Note.md/edit").text
        assert "const WIKI_UPLOAD_ENABLED = false" in served
        # The BUTTON, spelled as its opening tag. A bare `data-md="attach"`
        # substring is also in the inlined `editor.js` (it looks the button up
        # by that selector), so the naive check passes whether or not the
        # affordance is rendered -- this repo's own recurring trap: a
        # substring that matches the code TALKING about the feature.
        assert '<button type="button" data-md="attach"' not in served
        assert 'id="wiki-upload-input"' not in served


def test_the_edit_screen_offers_the_upload_affordance_and_its_bounds(client):
    from wiki_api.render import EMBEDDABLE_EXTENSIONS

    client.put("/pages/Note.md", json={"content": "# Note\n"})
    served = client.get("/wiki/Note.md/edit").text

    assert "const WIKI_UPLOAD_ENABLED = true" in served
    assert f"const WIKI_UPLOAD_MAX_BYTES = {_test_settings(client).max_upload_bytes}" in served
    assert '<button type="button" data-md="attach"' in served
    assert 'id="wiki-upload-input"' in served
    # The picker filters to what the wiki can show, from the same list the
    # route checks -- so the OS dialog cannot offer a type the POST rejects.
    for extension in EMBEDDABLE_EXTENSIONS:
        assert extension in served
