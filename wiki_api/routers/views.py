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
from wiki_api.templates import KATEX_HEAD, error_page, json_for_script, page_shell, version_badge

router = APIRouter(include_in_schema=False)


def _page_link(path: str) -> str:
    return f'<a href="/wiki/{quote(path)}">{escape(path)}</a>'


def _format_date(date: str) -> str:
    """Trims an ISO-8601 timestamp, as SimpleRCS's engine records it (e.g.
    "2026-08-04T18:10:20.442418"), down to minute precision for display --
    microseconds are noise no reader needs here. Falls back to the raw
    string unchanged if it doesn't look like that shape, rather than risk
    mangling a format this module doesn't own."""
    if len(date) >= 16 and date[10] == "T":
        return date[:16].replace("T", " ")
    return date


def _meta_text(author: str, date: str, message: str = "") -> str:
    suffix = f" — {escape(message)}" if message else ""
    return f'<span class="meta">{escape(author)} · {escape(_format_date(date))}{suffix}</span>'


def _doc_header(path: str, *, badge: str = "") -> str:
    return f'<div class="doc-header"><span class="doc-path">{escape(path)}</span>{badge}</div>'


def _render_diff_lines(diff_text: str) -> str:
    """Colorizes a unified diff line by line (`+`/`-`/`@@`), escaping each
    line individually rather than the whole blob first — same result,
    but keeps the "which line gets which class" logic working on plain
    text instead of having to reason about it post-escaping."""
    rendered = []
    for line in diff_text.splitlines():
        escaped = escape(line)
        if line.startswith(("+++", "---")):  # unified diff file headers, not add/del lines
            rendered.append(escaped)
        elif line.startswith("+"):
            rendered.append(f'<span class="diff-add">{escaped}</span>')
        elif line.startswith("-"):
            rendered.append(f'<span class="diff-del">{escaped}</span>')
        elif line.startswith("@@"):
            rendered.append(f'<span class="diff-hunk">{escaped}</span>')
        else:
            rendered.append(escaped)
    return "\n".join(rendered)


# -- page list ----------------------------------------------------------------


@router.get("/wiki")
def list_pages_view(storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    pages = storage.list_pages()
    items = "".join(
        f"<li>{version_badge(p.version)} {_page_link(p.path)} {_meta_text(p.author, p.date)}</li>"
        for p in sorted(pages, key=lambda p: p.path)
    )
    empty = "<li class='empty-state'>No pages yet — create the first one below.</li>"
    body = f"""
<h1>All pages ({len(pages)})</h1>
<p><a class="button" href="/wiki/{quote("untitled.md")}/edit">New page</a></p>
<ul class="page-list">{items or empty}</ul>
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
{_doc_header(path)}
<h1>Edit</h1>
<textarea id="wiki-editor" class="wiki-editor">{escape(content)}</textarea>
<div class="wiki-toolbar">
  <input id="wiki-message" type="text" placeholder="Edit summary (optional)">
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

    # "Delta spine": entries render newest-first (get_history's contract),
    # so index 0 is always HEAD. Fading opacity with distance from HEAD
    # (capped so old entries stay legible, not vanishing) visualizes the
    # actual reverse-delta storage model underneath -- HEAD is the one full
    # copy, everything behind it is progressively "further from the whole
    # picture" -- rather than being purely decorative.
    rows = []
    for i, e in enumerate(entries):
        fade = min(i * 0.09, 0.5)
        head_tag = '<span class="head-tag">HEAD</span>' if i == 0 else ""
        rows.append(
            f'<li class="delta-node" style="--fade:{fade:.2f}">'
            f"{head_tag}{version_badge(e.version)} "
            f"{_meta_text(e.author, e.date, e.message)} "
            f'<a href="/wiki/{quote(path)}/versions/{quote(e.version)}">view</a>'
            f"</li>"
        )
    rows_html = "".join(rows)

    diff_html = ""
    if a and b:
        try:
            diff_text = storage.diff_versions(path, a, b)
            diff_body = _render_diff_lines(diff_text) if diff_text else "(no textual difference)"
            diff_html = f'<h2>Diff {escape(a)} → {escape(b)}</h2><pre class="diff-view">{diff_body}</pre>'
        except VersionNotFoundError as exc:
            # A sub-section of an otherwise-successful history page, so a
            # full error_page here would be wrong — show it in place.
            diff_html = f"<p class='meta'>{escape(str(exc))}</p>"

    body = f"""
{_doc_header(path)}
<h1>History</h1>
<p>{_page_link(path)}</p>
<ol class="delta-spine">{rows_html or "<li class='empty-state'>No history yet.</li>"}</ol>
<form method="get" action="/wiki/{quote(path)}/history" class="diff-form">
  <label>Diff <input name="a" value="{escape(a or "")}" placeholder="from"></label>
  <label>→ <input name="b" value="{escape(b or "")}" placeholder="to"></label>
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
{_doc_header(path, badge=version_badge(version))}
<p class="meta">{_page_link(path)} · <a href="/wiki/{quote(path)}/history">history</a></p>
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
{_doc_header(path)}
<h1>{escape(path)}</h1>
<p>This page doesn't exist yet.</p>
<p><a class="button" href="/wiki/{quote(path)}/edit">Create this page</a></p>
"""
        return HTMLResponse(page_shell(path, body), status_code=404)

    _meta, body_md = markup.split_frontmatter(page.content)
    known_paths = storage.list_page_paths()
    content_html = render.render_page_html(body_md, known_paths)
    backlinks = storage.get_backlinks(path)
    backlinks_html = "".join(f"<li>{_page_link(p)}</li>" for p in backlinks)
    backlinks_html = backlinks_html or "<li class='empty-state'>No backlinks.</li>"

    body = f"""
{_doc_header(path, badge=version_badge(page.version, head=True))}
<div class="page-layout">
<article>{content_html}</article>
<aside class="page-aside">
  <p>{_meta_text(page.author, page.date)}<br>
    <a href="/wiki/{quote(path)}/edit">Edit</a>
    · <a href="/wiki/{quote(path)}/history">History</a>
  </p>
  <h2>Backlinks</h2>
  <ul class="backlinks">{backlinks_html}</ul>
</aside>
</div>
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
    empty = "<li class='empty-state'>No pages tagged.</li>"
    items = "".join(f"<li>{_page_link(p)}</li>" for p in sorted(matches)) or empty
    body = f"<h1>#{escape(tag)}</h1><ul class='page-list'>{items}</ul>"
    return HTMLResponse(page_shell(f"#{tag}", body))


@router.get("/recent-changes-page")
def recent_changes_view(storage: Annotated[WikiStorage, Depends(get_storage)]) -> HTMLResponse:
    changes = storage.get_recent_changes(limit=100)
    items = "".join(
        f"<li>{version_badge(c.version)} {_page_link(c.path)} {_meta_text(c.author, c.date, c.message)}</li>"
        for c in changes
    )
    empty = "<li class='empty-state'>Nothing yet.</li>"
    body = f"<h1>Recent changes</h1><ul class='page-list'>{items or empty}</ul>"
    return HTMLResponse(page_shell("Recent changes", body))
