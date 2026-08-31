"""Jinja2 environment + the small helpers the templates lean on.

Why a template engine at all, in a project whose README makes a point of
staying dependency-light: this file replaces an earlier `templates.py` that
assembled every screen with f-strings. The problem with that wasn't
verbosity, it was the DEFAULT — an f-string interpolation is raw unless the
author remembers `html.escape()` at that exact spot, so the failure mode is
a silent XSS that looks fine in review and in the browser. This project shipped
that bug at least once (see `json_for_script`'s docstring for the concrete
one: a page path containing `</script><img src=x onerror=...>`). Jinja2
inverts it: everything is escaped unless explicitly marked safe, and the
places that genuinely need raw HTML (server-rendered markdown, the vendored
graph script) now have to say so out loud, which is exactly where review
attention belongs.

What did NOT change, deliberately: no build step, no JS framework, no
runtime service, and the rendered output is byte-for-byte what the
f-string version produced (modulo HTML entity SPELLING -- Python's
`html.escape` writes `&quot;`/`&#x27;` where markupsafe writes
`&#34;`/`&#39;`; both decode to the identical characters, and nothing in
this app parses its own HTML output). The CSS moved out to a real
`wiki.css` file for the same reason the HTML moved to templates: as an
f-string it needed every one of its ~700 braces doubled.

Design: references FutureworkLabCorp's AxFlow SDK docs site
(docs.axflow.io) per the original kickoff Slack thread, which asked for
this project's style to follow it — superseding the earlier "delta/
archival" ledger palette (amber/brass, serif headings) from commit
6fe9188, which is retired. Every token in `wiki.css` traces back to
something actually found on that site (fetched and inspected directly),
not a guess at "what AxFlow-ish might look like":
  - Font stack is a verbatim copy of AxFlow's own `html { font-family:
    ... }` declaration (Pretendard, Inter, -apple-system, ...). Pretendard
    itself is NOT loaded as a webfont here, though — no `@font-face`, no
    CDN `<link>` — it's listed only as the first preference, so it's used
    if a viewer already has it installed and every other viewer falls
    through to Inter/system-ui with zero network cost. That keeps the
    "no external dependency for something this small" discipline the rest
    of this project follows (the one deliberate, pinned-and-documented
    exception being KaTeX, see `katex_head.html`) while still faithfully
    matching AxFlow's declared stack.
  - `--accent` is AxFlow's own brand hue/saturation
    (`--nextra-primary-hue: 220deg`, `--nextra-primary-saturation: 88%`,
    read out of their compiled CSS) converted to concrete hex at a chosen
    lightness per color-scheme (46% light / 62% dark, for contrast against
    that file's own background tones -- AxFlow doesn't expose a single
    fixed lightness itself).
  - Dark-mode `--bg` is AxFlow's exact `--nextra-bg-primary: #0a0a0a`.
  - `--add`/`--del` (diff view) come from AxFlow's Shiki syntax-highlighter
    token palette (their code blocks' ANSI green/red), not an arbitrary
    choice -- there's no diff view on their site to copy directly, so this
    is the closest real AxFlow-sourced color for that role.
No serif anywhere now (AxFlow's docs are sans throughout); headings lean
on weight instead of a second typeface for hierarchy. Monospace keeps
version/metadata/code visually distinct, same as before, just reordered
to put JetBrains Mono first to match AxFlow's own code-font stack.
"""

import json
import logging
from pathlib import Path
from urllib.parse import quote

from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from markupsafe import Markup

from wiki_api import office
from wiki_api.config import get_settings
from wiki_api.snapshot_status import read_snapshot_status

TEMPLATE_DIR = Path(__file__).parent / "templates"

# `wiki_api/templates/` MUST stay `git add`ed, for the same reason main.py
# documents for `wiki_api/static/`: the three reads below happen at IMPORT
# time -- before uvicorn even starts serving -- so a missing directory is a
# hard crash at process startup, not a 500 on the first request that needs
# it. That failure is easy to create by accident, because an untracked new
# directory is invisible to both `git add -u` and `git commit -a`.

# Read as a plain file, not rendered as a template: `wiki.css` contains no
# Jinja delimiters today, but CSS is one of the few languages where `{{`
# can legitimately appear (an empty rule directly inside a media query),
# and a stylesheet has nothing to interpolate anyway. Loaded once at
# import -- it's inlined into every page's `<style>`, same as before, so
# there's no per-request file read.
_CSS = (TEMPLATE_DIR / "wiki.css").read_text(encoding="utf-8")

# The inline scripts, kept as real `.js` files rather than template
# text: all are pure client-side JS with no interpolation of their own
# (the values they need are declared as `const`s just above them, in the
# templates, so they can go through `json_for_script`). Keeping them out
# of the templates means an editor treats them as JavaScript and nothing
# has to think about whether a JS object literal might collide with a
# Jinja delimiter.
_EDIT_SAVE_JS = (TEMPLATE_DIR / "js" / "edit_save.js").read_text(encoding="utf-8")
_EDITOR_JS = (TEMPLATE_DIR / "js" / "editor.js").read_text(encoding="utf-8")
_GRAPH_JS = (TEMPLATE_DIR / "js" / "graph.js").read_text(encoding="utf-8")
_MERMAID_JS = (TEMPLATE_DIR / "js" / "mermaid_init.js").read_text(encoding="utf-8")
_OFFICE_PREVIEW_JS = (TEMPLATE_DIR / "js" / "office_preview.js").read_text(encoding="utf-8")
#: The Office chip + preview dialog stylesheet, kept OUT of `_CSS` because
#: `base.html` inlines that one into every page and this one is only ever
#: needed on a page carrying an `![[report.xlsx]]` embed. `view_page.html`
#: emits it inside the same `{% if needs_office %}` block that already gates
#: `OFFICE_PREVIEW_JS`. See `office.css`'s own header for the measurement.
_OFFICE_CSS = (TEMPLATE_DIR / "office.css").read_text(encoding="utf-8")
_SIDEBAR_JS = (TEMPLATE_DIR / "js" / "sidebar.js").read_text(encoding="utf-8")


logger = logging.getLogger(__name__)


def json_for_script(value: object) -> Markup:
    """JSON-encodes `value` for safe embedding inside an inline `<script>` block.

    `json.dumps` alone is NOT enough, even though its output is always a
    syntactically valid JS literal: browsers scan `<script>` raw-text
    content for the literal byte sequence `</script` at the HTML-tokenizer
    level, *before and independent of* JS parsing. A value containing that
    sequence closes the script element early and lets an attacker inject
    arbitrary following markup, executed as new HTML/JS — a real, reflected
    XSS this project's own review caught (a page path containing
    `</script><img src=x onerror=...>` closed the edit page's script block
    early and ran the payload; page paths are otherwise unrestricted in
    which characters they may contain — see LocalFileStorage._normalize_rel_path).

    Escaping `<`/`>`/`&` as their `\\uXXXX` JS-unicode-escape equivalents
    (valid anywhere inside a JS string literal) neutralizes the raw
    `</script`/`<!--`/`&`-based sequences a browser's tokenizer looks for,
    while leaving the *value* JS ultimately parses back out unchanged. This
    is the same scheme Django's `json_script` template filter uses.

    U+2028/U+2029 (LINE/PARAGRAPH SEPARATOR) are also escaped explicitly,
    even though Python's `json.dumps` already `\\u`-escapes them today via
    its default `ensure_ascii=True` (verified: unlike JavaScript's own
    `JSON.stringify`, which does NOT escape non-ASCII by default and is the
    usual source of this particular gap in other languages/frameworks).
    Escaping them here too means this function's safety doesn't silently
    depend on that stdlib default never changing at a call site — e.g. a
    future `json.dumps(value, ensure_ascii=False)` elsewhere reusing this
    pattern wouldn't reopen the hole.

    Returns `Markup` (not `str`) so a template can interpolate it directly
    without Jinja's autoescaping turning the JSON's own `"` delimiters into
    `&#34;` and breaking the literal. That's safe precisely BECAUSE of the
    escaping above -- this function's whole job is to make its output inert
    inside a `<script>` element -- and it's the one place in these templates
    where "trust me" is the correct annotation rather than a smell.
    """
    encoded = json.dumps(value)
    # The ONE case where wrapping attacker-controlled input in
    # Markup is correct rather than a bug: the replacements below are exactly
    # what makes the result inert inside a `<script>` element, and that
    # neutralization is this function's entire reason to exist. Letting Jinja
    # autoescape it instead would rewrite the JSON's own `"` delimiters into
    # `&#34;` and break the literal it's meant to produce.
    return Markup(  # noqa: S704
        encoded.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )


def format_date(date: str) -> str:
    """Trims an ISO-8601 timestamp, as SimpleRCS's engine records it (e.g.
    "2026-08-04T18:10:20.442418"), down to minute precision for display --
    microseconds are noise no reader needs here. Falls back to the raw
    string unchanged if it doesn't look like that shape, rather than risk
    mangling a format this module doesn't own."""
    if len(date) >= 16 and date[10] == "T":
        return date[:16].replace("T", " ")
    return date


env = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    # Explicit `default=True` on top of the `.html` mapping: the templates
    # here are all `.html`, but a future `.txt`/`.svg` one would silently
    # render UNescaped under `select_autoescape`'s defaults -- exactly the
    # opt-in-escaping failure mode this whole module exists to remove.
    autoescape=select_autoescape(enabled_extensions=("html",), default_for_string=True, default=True),
    # Both off, and `keep_trailing_newline` on, so a template's bytes are
    # the response's bytes: this port is verified by byte-comparing every
    # screen's output against the pre-port f-string version, and the
    # convenience whitespace modes would silently rewrite that output.
    # Whitespace is controlled explicitly with `{%-`/`-%}` where a block
    # tag would otherwise leave a stray newline.
    trim_blocks=False,
    lstrip_blocks=False,
    keep_trailing_newline=True,
    # A missing/misspelled context variable raises instead of rendering as
    # an empty string. Worth the strictness here specifically: these
    # templates carry real security-relevant conditionals (the `hidden`
    # attributes on graph fallback rows, the sidebar's `aria-current`), and
    # Jinja's default `Undefined` would render a typo'd one as silently
    # absent -- a wrong page that still looks plausible.
    undefined=StrictUndefined,
)

# `quote` with its default `safe="/"`: page paths and hierarchical tags are
# both slash-separated, and the `/` is structure, not data -- escaping it
# would only make every href in this app unreadable while resolving to the
# exact same route. NOT because a `%2F` would fail to route (an earlier
# version of this comment said the receiving `{path:path}`/`{tag:path}`
# routes "expect real separators, not `%2F`" -- corrected in round 47,
# measured): uvicorn percent-decodes the request target into `scope["path"]`
# BEFORE Starlette matches anything (h11_impl/httptools_impl both call
# `unquote`), so `/tags/project%2Fsub` and `/tags/project/sub` reach
# tag_view() as the identical string and answer byte-identical responses.
# What the shared `safe="/"` actually buys is that client- and
# server-rendered hrefs for the same target come out byte-identical -- see
# render.py's render_tag() and templates/js/graph.js's own hrefFor() for the
# two other places this same rule is applied.
env.filters["urlpath"] = lambda value: quote(str(value))
env.filters["format_date"] = format_date
# The spreadsheet gutter's column headers: `0` -> `A`, `26` -> `AA`. A filter
# rather than a precomputed list on the `Sheet` dataclass, because the labels
# are a pure function of an index over a fixed alphabet -- nothing about them
# comes from the workbook, and carrying `_MAX_COLUMNS` copies of "A".."AN"
# through the data model would only make that harder to see. Lives in
# `office.py` so the alphabet sits next to `_column_index()`, its inverse.
env.filters["column_letter"] = office.column_label
# These are Markup because they ARE markup: static asset files that
# ship with this package, read off disk at import, containing no request data
# and no interpolation of any kind. Nothing user-controlled reaches them --
# the values the two scripts need are declared as `const`s in the templates
# and go through `json_for_script` above. If any of these ever gains a
# formatting hole, this is the line that has to change.
env.globals["CSS"] = Markup(_CSS)  # noqa: S704
env.globals["EDIT_SAVE_JS"] = Markup(_EDIT_SAVE_JS)  # noqa: S704
env.globals["EDITOR_JS"] = Markup(_EDITOR_JS)  # noqa: S704
env.globals["GRAPH_JS"] = Markup(_GRAPH_JS)  # noqa: S704
env.globals["MERMAID_JS"] = Markup(_MERMAID_JS)  # noqa: S704
env.globals["OFFICE_CSS"] = Markup(_OFFICE_CSS)  # noqa: S704
env.globals["OFFICE_PREVIEW_JS"] = Markup(_OFFICE_PREVIEW_JS)  # noqa: S704
env.globals["SIDEBAR_JS"] = Markup(_SIDEBAR_JS)  # noqa: S704
env.globals["json_for_script"] = json_for_script


def snapshot_banner() -> object | None:
    """The vault snapshot status, but only when it is worth interrupting for.

    A Jinja global rather than a context key on all 8 view routes: every page
    needs it, no page's logic is about it, and threading it through each route
    would put backup plumbing into handlers that have nothing to do with
    backups. `base.html` calls this once per render.

    Returns `None` when there is nothing to say, which is the normal case --
    including when no snapshot tool is installed at all (see
    `SnapshotStatus.alarming` for why absence must stay quiet).

    Swallows everything. This runs on EVERY page, error pages included, so an
    exception here would take the whole wiki down to complain that a backup is
    behind -- a reporter that can cause the outage it reports.
    """
    try:
        settings = get_settings()
        status = read_snapshot_status(settings.root, stale_after_hours=settings.snapshot_stale_after_hours)
    except Exception:  # noqa: BLE001 -- see the docstring: never break a render
        logger.exception("could not read the vault snapshot status")
        return None
    return status if status.alarming else None


env.globals["snapshot_banner"] = snapshot_banner


def render(template_name: str, /, **context: object) -> str:
    # Defaulted here rather than with `|default(...)` in base.html: every
    # screen's template extends that shell, so leaving these to each call
    # site would mean repeating them at ~20 `html_response(...)` calls in
    # routers/views.py just to satisfy StrictUndefined.
    context.setdefault("sidebar", None)
    context.setdefault("toc", False)
    return env.get_template(template_name).render(**context)


def html_response(template_name: str, /, status_code: int = 200, **context: object) -> HTMLResponse:
    return HTMLResponse(render(template_name, **context), status_code=status_code)


def error_response(status_code: int, detail: str, *, sidebar: object = None) -> HTMLResponse:
    """The styled HTML error shell every route in routers/views.py falls back
    to, rather than letting wiki_api/errors.py's app-wide JSON handlers dump
    `application/json` into an HTML view.

    `sidebar=None` means "don't render one at all" -- used by the handlers
    for storage-level failures (a misconfigured/unreadable WIKI_ROOT), where
    building a sidebar would just hit the same failure again. See
    list_pages_view's own comment in routers/views.py.
    """
    return html_response(
        "error.html",
        status_code=status_code,
        title=f"Error {status_code}",
        status=status_code,
        detail=detail,
        sidebar=sidebar,
    )
