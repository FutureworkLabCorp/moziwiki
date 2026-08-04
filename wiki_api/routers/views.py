"""Server-rendered HTML views — the 4 screens from docs/POC_SPEC.md §5.3:
page list, page view, page edit, and history/diff. Plus two small extras
that fall out of the same on-the-fly philosophy: a tag index and a
recent-changes page.

No template engine (see wiki_api/templates.py's docstring for why) and no
JS framework. The one place this uses any JavaScript at all is the edit
page's Save button, which just `fetch()`s the existing `PUT /pages/{path}`
JSON API rather than duplicating write_page's logic behind a second,
form-POST code path — see `_edit_page`.

Route registration order matters here exactly the way it does in
routers/pages.py (see that file's module docstring): `/edit` and
`/history` are literal suffixes a valid `*.md` page path can never end
with, so — like `/history`/`/diff` in pages.py — they're safe by
construction as long as they're declared before the bare view route below.
`/versions/{version:version}` reuses the same custom "version" path
converter pages.py registers (registration is process-global, and
routers.pages is always imported before this module — see main.py) for the
same reason it's needed there: the plain default converter matches any
non-slash text, including one ending in `.md`, which would otherwise let
this route hijack a real page whose path happens to contain a `versions`
segment. Don't reorder these routes, and don't drop `:version`.
"""

from html import escape
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse

from wiki_api import (
    converters,  # noqa: F401 -- imported for its registration side-effect, not used by name
    markup,
    render,
)
from wiki_api.dependencies import get_storage
from wiki_api.storage.base import WikiStorage
from wiki_api.storage.exceptions import PageNotFoundError, VersionNotFoundError
from wiki_api.templates import KATEX_HEAD, error_page, json_for_script, page_shell

router = APIRouter(include_in_schema=False)


def _page_link(path: str) -> str:
    return f'<a href="/wiki/{quote(path)}">{escape(path)}</a>'


def _meta_span(version: str, author: str, date: str, message: str = "") -> str:
    suffix = f" — {escape(message)}" if message else ""
    return f'<span class="meta">v{escape(version)} · {escape(author)} · {escape(date)}{suffix}</span>'


# -- page list ----------------------------------------------------------------


@router.get("/wiki")
def list_pages_view(storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    pages = storage.list_pages()
    items = "".join(
        f"<li>{_page_link(p.path)} {_meta_span(p.version, p.author, p.date)}</li>"
        for p in sorted(pages, key=lambda p: p.path)
    )
    body = f"""
<h1>All pages ({len(pages)})</h1>
<p><a href="/wiki/{quote("untitled.md")}/edit">+ New page</a></p>
<ul class="page-list">{items or "<li><em>No pages yet.</em></li>"}</ul>
"""
    return HTMLResponse(page_shell("Wiki", body))


# -- suffixed routes: must come before the bare "/wiki/{path:path}" view below --


@router.get("/wiki/{path:path}/edit")
def edit_page_view(path: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    try:
        page = storage.read_page(path)
        content = page.content
    except PageNotFoundError:
        content = ""

    # templates.json_for_script (not json.dumps, and not an f-string
    # interpolation) is what makes this safe: `path` only has to avoid
    # control characters and a `.md` suffix to pass page-path validation
    # (see LocalFileStorage._normalize_rel_path) -- quotes, backslashes,
    # and `</script>` are all legal in a page path, so anything less than
    # json_for_script's escaping is a script-injection bug (see its
    # docstring -- this exact spot is the one that had it).
    path_js = json_for_script(path)
    body = f"""
<h1>Editing {escape(path)}</h1>
<textarea id="wiki-editor" class="wiki-editor">{escape(content)}</textarea>
<div class="wiki-toolbar">
  <input id="wiki-message" type="text" placeholder="Edit summary (optional)" style="flex:1">
  <button onclick="saveWikiPage()">Save</button>
  <a href="/wiki/{quote(path)}">Cancel</a>
</div>
<script>
const WIKI_PAGE_PATH = {path_js};
async function saveWikiPage() {{
  const content = document.getElementById('wiki-editor').value;
  const message = document.getElementById('wiki-message').value;
  const resp = await fetch('/pages/' + WIKI_PAGE_PATH.split('/').map(encodeURIComponent).join('/'), {{
    method: 'PUT',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{content, message}}),
  }});
  if (resp.ok) {{
    window.location.href = '/wiki/' + WIKI_PAGE_PATH.split('/').map(encodeURIComponent).join('/');
  }} else {{
    const errBody = await resp.json().catch(() => ({{}}));
    alert('Save failed: ' + (errBody.detail || resp.status));
  }}
}}
</script>
"""
    return HTMLResponse(page_shell(f"Editing {path}", body))


@router.get("/wiki/{path:path}/history")
def history_view(
    path: str,
    storage: Annotated[WikiStorage, Depends(get_storage)],
    a: str | None = None,
    b: str | None = None,
) -> HTMLResponse:
    try:
        entries = storage.get_history(path)
    except PageNotFoundError as exc:
        # Rendered as a page_shell-wrapped HTML page, not left to the
        # app-wide JSON exception handlers in wiki_api/errors.py: those are
        # correct for the JSON API, but would otherwise dump raw
        # application/json into this HTML view, breaking out of the wiki
        # UI shell (no nav, no styling) — the same reasoning view_page
        # already applies for its own PageNotFoundError case.
        return HTMLResponse(error_page(404, str(exc)), status_code=404)

    rows = "".join(
        f"<li>v{escape(e.version)} — {escape(e.author)}, {escape(e.date)}"
        f"{' — ' + escape(e.message) if e.message else ''}"
        f' <a href="/wiki/{quote(path)}/versions/{quote(e.version)}">view</a></li>'
        for e in entries
    )
    diff_html = ""
    if a and b:
        try:
            diff_text = escape(storage.diff_versions(path, a, b)) or "(no textual difference)"
            diff_html = f"<h2>Diff {escape(a)} → {escape(b)}</h2><pre>{diff_text}</pre>"
        except VersionNotFoundError as exc:
            # A sub-section of an otherwise-successful history page, so a
            # full error_page here would be wrong — show it in place.
            diff_html = f"<p class='meta'>{escape(str(exc))}</p>"
    body = f"""
<h1>History: {escape(path)}</h1>
<p>{_page_link(path)}</p>
<ul class="history-list">{rows or "<li><em>No history.</em></li>"}</ul>
<form method="get" action="/wiki/{quote(path)}/history">
  <label>Diff from <input name="a" value="{escape(a or "")}" size="6"></label>
  <label>to <input name="b" value="{escape(b or "")}" size="6"></label>
  <button type="submit">Compare</button>
</form>
{diff_html}
"""
    return HTMLResponse(page_shell(f"History: {path}", body))


@router.get("/wiki/{path:path}/versions/{version:version}")
def version_view(path: str, version: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    try:
        page = storage.get_version(path, version)
    except (PageNotFoundError, VersionNotFoundError) as exc:
        return HTMLResponse(error_page(404, str(exc)), status_code=404)
    body = f"""
<h1>{escape(path)} @ v{escape(version)}</h1>
<p>{_page_link(path)} · <a href="/wiki/{quote(path)}/history">history</a></p>
<pre>{escape(page.content)}</pre>
"""
    return HTMLResponse(page_shell(f"{path} @ v{version}", body))


# -- bare page view -------------------------------------------------------------


@router.get("/wiki/{path:path}")
def view_page(path: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    try:
        page = storage.read_page(path)
    except PageNotFoundError:
        body = f"""
<h1>{escape(path)}</h1>
<p><em>This page doesn't exist yet.</em></p>
<p><a href="/wiki/{quote(path)}/edit">Create it</a></p>
"""
        return HTMLResponse(page_shell(path, body), status_code=404)

    _meta, body_md = markup.split_frontmatter(page.content)
    known_paths = storage.list_page_paths()
    content_html = render.render_page_html(body_md, known_paths)
    backlinks = storage.get_backlinks(path)
    backlinks_html = "".join(f"<li>{_page_link(p)}</li>" for p in backlinks) or "<li><em>No backlinks.</em></li>"

    body = f"""
<article>{content_html}</article>
<p class="meta">v{escape(page.version)} · {escape(page.author)} · {escape(page.date)}
  · <a href="/wiki/{quote(path)}/edit">Edit</a>
  · <a href="/wiki/{quote(path)}/history">History</a>
</p>
<h2>Backlinks</h2>
<ul class="backlinks">{backlinks_html}</ul>
"""
    # Only pages that actually contain math pay for loading KaTeX (a CDN
    # round-trip from the viewer's browser, not this server -- see
    # templates.KATEX_HEAD's docstring for why that's an accepted, scoped
    # exception rather than a silent violation of the "no external
    # services" principle). Detected by the CSS class mistune's own math
    # plugin renders math spans/divs with, not by re-scanning raw markdown.
    extra_head = KATEX_HEAD if 'class="math"' in content_html else ""
    return HTMLResponse(page_shell(path, body, extra_head=extra_head))


# -- tags + recent changes -----------------------------------------------------


@router.get("/tags/{tag}")
def tag_view(tag: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    matches = []
    for p in storage.list_page_paths():
        content = storage.read_page(p).content
        if tag in markup.extract_tags(content):
            matches.append(p)
    items = "".join(f"<li>{_page_link(p)}</li>" for p in sorted(matches)) or "<li><em>No pages tagged.</em></li>"
    body = f"<h1>#{escape(tag)}</h1><ul class='page-list'>{items}</ul>"
    return HTMLResponse(page_shell(f"#{tag}", body))


@router.get("/recent-changes-page")
def recent_changes_view(storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    changes = storage.get_recent_changes(limit=100)
    items = "".join(
        f"<li>{_page_link(c.path)} {_meta_span(c.version, c.author, c.date, c.message)}</li>" for c in changes
    )
    body = f"<h1>Recent changes</h1><ul class='page-list'>{items or '<li><em>Nothing yet.</em></li>'}</ul>"
    return HTMLResponse(page_shell("Recent changes", body))
