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
f-string it needed every one of its ~700 braces doubled. That
byte-for-byte claim is about the PORT and is now historical in one
respect: round 56 replaced the inline `<style>` block with a
`<link rel="stylesheet">` to `/static/wiki.css`, deliberately, and the
measurement is in docs/SPEC.md §5.3.1.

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

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import quote

from fastapi.responses import HTMLResponse
from jinja2 import (
    ChoiceLoader,
    Environment,
    FileSystemLoader,
    PrefixLoader,
    StrictUndefined,
    pass_context,
    select_autoescape,
)
from jinja2.runtime import Context
from markupsafe import Markup

from moziwiki import markup, office
from moziwiki.config import get_settings
from moziwiki.plugins import Wiki, load, unwrap
from moziwiki.render import RESERVED_STRUCTURAL_IDS, render_page_html
from moziwiki.render_inputs import asset_paths
from moziwiki.snapshot_status import read_snapshot_status
from moziwiki.storage.base import WikiStorage

TEMPLATE_DIR = Path(__file__).parent / "templates"
#: The directory `main.py` mounts at `/static`, named HERE rather than spelled
#: out a second time there: this module reads a file out of it at import and
#: builds the URL the pages link to, so if the two spellings ever disagreed
#: the page would link a path nothing serves -- and that failure is silent
#: (see `CSS_URL` below). One constant, two users.
STATIC_DIR = Path(__file__).parent / "static"

# Both directories MUST stay `git add`ed, and for a stronger reason than the
# mount's own `check_dir=True`: the reads below happen at IMPORT time --
# before uvicorn even starts serving -- and they are for INDIVIDUAL FILES,
# nine of them, so a missing one is a hard crash at process startup rather
# than a 500 on the first request that needs it. That failure is easy to
# create by accident, because an untracked file is invisible to both
# `git add -u` and `git commit -a` while being indistinguishable from a
# committed one in the working tree the tests run against.
# `test_templates_directory_has_no_untracked_files` and its `static/`
# sibling in tests/test_main.py are what actually hold this.

# Read as a plain file, not rendered as a template: `wiki.css` contains no
# Jinja delimiters today, but CSS is one of the few languages where `{{`
# can legitimately appear (an empty rule directly inside a media query),
# and a stylesheet has nothing to interpolate anyway.
#
# Two reasons to keep reading it at import now that it is SERVED from
# `/static/wiki.css` rather than inlined, and neither is the old one
# ("no per-request file read" -- StaticFiles does that read now, and its
# own conditional-GET handling is why that is fine):
#   1. A missing or unreadable stylesheet becomes a hard crash at process
#      start instead of a page that renders UNSTYLED. A 404 on a
#      `<link rel="stylesheet">` is invisible to the server and nearly
#      invisible to a reader who has never seen the styled version, so the
#      loud failure has to be manufactured here -- the mount alone cannot
#      produce it.
#   2. `_CSS` is no longer WHAT IS SHIPPED. It is the fingerprint source
#      for `CSS_URL` below, and it is the string ~8 CSS guards in
#      tests/test_wiki_views.py and tests/test_office_preview.py read to
#      assert properties of the shipped stylesheet (every WCAG contrast
#      pair among them). Those guards now assert a property of a string
#      rather than of the response, so something has to tie the two back
#      together: `test_the_stylesheet_the_page_links_is_the_stylesheet_
#      this_process_read` GETs the linked href and byte-compares it against
#      this value. That test is the ONLY thread between them -- do not
#      weaken it to a check that a `<link>` merely exists.
_CSS = (STATIC_DIR / "wiki.css").read_text(encoding="utf-8")
#: The URL `base.html` links, fingerprinted with the stylesheet's own
#: content. StaticFiles answers a conditional request (it sends `ETag` and
#: `Last-Modified` and returns 304 to `If-None-Match`) but sends no
#: `Cache-Control` at all, so without a query string RFC 9111's heuristic
#: freshness leaves a browser free to keep serving a stale sheet for a while
#: after a deploy. A CONTENT hash rather than a version string or the file's
#: mtime: a version string has to be remembered by whoever edits the CSS, and
#: an mtime changes on a `git clone` that changed nothing. Truncated to 12 hex
#: characters -- this is a cache key, not a signature.
#:
#: What this invalidates is the URL, not the transfer. StaticFiles' own ETag
#: is an md5 of (mtime, size), so re-deploying byte-identical CSS still costs
#: one full re-download on the next revalidation even though this URL did not
#: change (measured: `os.utime` alone changes the ETag and a conditional GET
#: answers 200, not 304).
CSS_URL = f"/static/wiki.css?v={hashlib.sha256(_CSS.encode()).hexdigest()[:12]}"

# The inline scripts, kept as real `.js` files rather than template
# text: all are pure client-side JS with no interpolation of their own
# (the values they need are declared as `const`s just above them, in the
# templates, so they can go through `json_for_script`). Keeping them out
# of the templates means an editor treats them as JavaScript and nothing
# has to think about whether a JS object literal might collide with a
# Jinja delimiter.
_BACKLINKS_JS = (TEMPLATE_DIR / "js" / "backlinks.js").read_text(encoding="utf-8")
_COLOR_SCHEME_JS = (TEMPLATE_DIR / "js" / "color_scheme.js").read_text(encoding="utf-8")
_EDIT_SAVE_JS = (TEMPLATE_DIR / "js" / "edit_save.js").read_text(encoding="utf-8")
_EDITOR_JS = (TEMPLATE_DIR / "js" / "editor.js").read_text(encoding="utf-8")
_GRAPH_JS = (TEMPLATE_DIR / "js" / "graph.js").read_text(encoding="utf-8")
_MERMAID_JS = (TEMPLATE_DIR / "js" / "mermaid_init.js").read_text(encoding="utf-8")
_OFFICE_PREVIEW_JS = (TEMPLATE_DIR / "js" / "office_preview.js").read_text(encoding="utf-8")
#: The Office chip + preview dialog stylesheet, kept OUT of `_CSS` and still
#: INLINE. The gate's original argument was that `base.html` inlined `wiki.css`
#: into every page, which is no longer true -- but the gate does not rest on
#: that comparison. It rests on its own footing: a page emits what it uses,
#: and these rules have nothing to apply to unless the page carries an
#: `![[report.xlsx]]` embed. `view_page.html` emits it in the head, on the
#: `{% if needs_office %}` condition that also gates `OFFICE_PREVIEW_JS`. See
#: `office.css`'s own header for the measurement. Whether this one should
#: follow `wiki.css` out to a linked file is a real, open question and
#: deliberately not answered here (docs/SPEC.md §5.3.1): it would trade one
#: inlined blob on a handful of pages for a second request on those pages,
#: which is a different trade from the one the global sheet made.
_OFFICE_CSS = (TEMPLATE_DIR / "office.css").read_text(encoding="utf-8")
_PAGE_URL_JS = (TEMPLATE_DIR / "js" / "page_url.js").read_text(encoding="utf-8")
_FIND_PAGE_JS = (TEMPLATE_DIR / "js" / "find_page.js").read_text(encoding="utf-8")
_SIDEBAR_JS = (TEMPLATE_DIR / "js" / "sidebar.js").read_text(encoding="utf-8")
_TITLE_SEARCH_JS = (TEMPLATE_DIR / "js" / "title_search.js").read_text(encoding="utf-8")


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


def version_label(version: str) -> str:
    """How a version reads on a screen: `v1.2` for SimpleRCS, `ddad285` for git.

    For display only. Links and `If-Match` carry the full version, because seven
    digits can come to name two commits.
    """
    return f"v{version}" if "." in version else version[:7]


_BUILTIN_TEMPLATES = FileSystemLoader(TEMPLATE_DIR)

env = Environment(
    loader=_BUILTIN_TEMPLATES,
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
env.filters["page_url"] = markup.page_url
env.filters["page_name"] = markup.page_name
env.globals["PAGE_URL_KEEPS_MD"] = markup.PAGE_URL_KEEPS_MD
env.filters["format_date"] = format_date
env.filters["version_label"] = version_label
# The spreadsheet gutter's column headers: `0` -> `A`, `26` -> `AA`. A filter
# rather than a precomputed list on the `Sheet` dataclass, because the labels
# are a pure function of an index over a fixed alphabet -- nothing about them
# comes from the workbook, and carrying `_MAX_COLUMNS` copies of "A".."AN"
# through the data model would only make that harder to see. Lives in
# `office.py` so the alphabet sits next to `_column_index()`, its inverse.
env.filters["column_letter"] = office.column_label
# A plain `str`, and ABOVE the `Markup` block below on purpose: this is a URL
# that goes in an attribute, so it is exactly the kind of value that should be
# autoescaped like any other. It is not markup and must not be marked as such
# -- the global stylesheet stopped being one of the trust-boundary values the
# moment it stopped being inlined.
env.globals["CSS_URL"] = CSS_URL
# These are Markup because they ARE markup: static asset files that
# ship with this package, read off disk at import, containing no request data
# and no interpolation of any kind. Nothing user-controlled reaches them --
# the values the two scripts need are declared as `const`s in the templates
# and go through `json_for_script` above. If any of these ever gains a
# formatting hole, this is the line that has to change.
env.globals["BACKLINKS_JS"] = Markup(_BACKLINKS_JS)  # noqa: S704
env.globals["COLOR_SCHEME_JS"] = Markup(_COLOR_SCHEME_JS)  # noqa: S704
env.globals["EDIT_SAVE_JS"] = Markup(_EDIT_SAVE_JS)  # noqa: S704
env.globals["EDITOR_JS"] = Markup(_EDITOR_JS)  # noqa: S704
env.globals["FIND_PAGE_JS"] = Markup(_FIND_PAGE_JS)  # noqa: S704
env.globals["GRAPH_JS"] = Markup(_GRAPH_JS)  # noqa: S704
env.globals["MERMAID_JS"] = Markup(_MERMAID_JS)  # noqa: S704
env.globals["OFFICE_CSS"] = Markup(_OFFICE_CSS)  # noqa: S704
env.globals["OFFICE_PREVIEW_JS"] = Markup(_OFFICE_PREVIEW_JS)  # noqa: S704
env.globals["PAGE_URL_JS"] = Markup(_PAGE_URL_JS)  # noqa: S704
env.globals["SIDEBAR_JS"] = Markup(_SIDEBAR_JS)  # noqa: S704
env.globals["TITLE_SEARCH_JS"] = Markup(_TITLE_SEARCH_JS)  # noqa: S704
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


def shell_wiki(storage: WikiStorage, path: str = "") -> Wiki:
    """What the macros in a screen's templates work with. `path` is the page the
    screen is about. Reads nothing until a macro does."""
    return Wiki(storage, path, load(get_settings().plugin_dir))


def plugin_html(wiki: Wiki, text: str, page_html: str = "") -> str:
    """The Markdown a plugin answered, with the links and attachments it has in
    a page. An id that `page_html` has stays the page's, for the links to it."""
    return render_page_html(
        text,
        wiki.pages,
        used_ids={*RESERVED_STRUCTURAL_IDS, *re.findall(r' id="([^"]+)"', page_html)},
        alias_index=wiki.alias_index,
        # Walks the whole wiki, on every screen for a macro in the shell. All that needs it has a `[`.
        asset_paths=asset_paths(wiki.storage) if "[" in text else None,
    )


@pass_context
def _macro(context: Context, name: str, args: object = "") -> str:
    """`{{ macro("Name", "args") }}` shows what `<<Name(args)>>` shows in a page.

    One paragraph comes without its `<p>`, to fit in a line. Nothing is shown on
    a screen that has no `wiki`, which is the one for a storage that cannot be read.
    """
    wiki: Wiki | None = context.get("wiki")
    if wiki is None:
        return ""
    if not wiki.find(name, "macro"):
        return f"<<{name}({args})>>"
    html = wiki.run(name, "macro", str(args), lambda text: plugin_html(wiki, text, context.get("content_html", "")))
    # HTML already: `Wiki.run` renders whatever a plugin did not mark as such.
    return Markup(unwrap(html))  # noqa: S704


env.globals["macro"] = _macro
env.globals["theme_css_url"] = lambda: None


def use_theme(folder: Path, storage: WikiStorage) -> None:
    """Puts `folder`'s templates in front of the built-in ones of the same name,
    which stay reachable as `default/<name>`, and links its `static/theme.css`.

    Raises for a template at the top of `folder` that does not compile, and for
    a shell that does not render: every page extends it, the error page included.
    """

    def theme_css_url() -> str | None:
        # Read per page, so that an edit to the file shows on the next reload.
        try:
            return f"/theme/theme.css?v={(folder / 'static' / 'theme.css').stat().st_mtime_ns:x}"
        except FileNotFoundError:
            return None

    env.loader = ChoiceLoader(
        [FileSystemLoader(folder), _BUILTIN_TEMPLATES, PrefixLoader({"default": _BUILTIN_TEMPLATES})]
    )
    env.globals["theme_css_url"] = theme_css_url
    for name in sorted(os.listdir(folder)):  # raises for a folder that cannot be read, where `glob` finds nothing
        if name.endswith(".html") and not name.startswith("."):  # `._x.html` and `.#x.html` are not templates
            env.get_template(name)
    for wiki in (None, shell_wiki(storage)):  # the shell has a sidebar only with one
        error_response(500, "", wiki=wiki)


def render(template_name: str, /, **context: object) -> str:
    # Defaulted here rather than with `|default(...)` in base.html: every
    # screen's template extends that shell, so leaving these to each call
    # site would mean repeating them at ~20 `html_response(...)` calls in
    # routers/views.py just to satisfy StrictUndefined.
    context.setdefault("wiki", None)
    context.setdefault("toc", False)
    return env.get_template(template_name).render(**context)


def html_response(template_name: str, /, status_code: int = 200, **context: object) -> HTMLResponse:
    return HTMLResponse(render(template_name, **context), status_code=status_code)


def error_response(status_code: int, detail: str, *, wiki: Wiki | None = None) -> HTMLResponse:
    """The styled HTML error shell every route in routers/views.py falls back
    to, rather than letting moziwiki/errors.py's app-wide JSON handlers dump
    `application/json` into an HTML view.

    `wiki=None` means "no sidebar and no macros at all" -- used by the handlers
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
        wiki=wiki,
    )
