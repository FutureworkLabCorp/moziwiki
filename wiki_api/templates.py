"""Minimal HTML page shell + fragment builders for the wiki UI.

Plain f-strings, not a template engine: this is 4 small screens (see
docs/POC_SPEC.md §5.3), and pulling in Jinja2 (or similar) for that is more
new-dependency-and-machinery than the job needs — consistent with the
"lightweight" principle driving the rest of this POC. All user-controlled
text passed into these functions must already be HTML-escaped by the caller
(or come from a trusted renderer like wiki_api.render, which escapes as
part of markdown rendering) — these functions do no escaping of their own
except where noted.
"""

import json
from html import escape

_CSS = """
:root { color-scheme: light dark; }
body {
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  max-width: 860px; margin: 0 auto; padding: 1.5rem;
  line-height: 1.6;
}
nav { margin-bottom: 1.5rem; font-size: 0.9rem; }
nav a { margin-right: 1rem; }
h1, h2, h3 { line-height: 1.3; }
a.wikilink-new { color: #b3261e; }
a.wikilink { text-decoration: none; border-bottom: 1px solid currentColor; }
a.wikitag { text-decoration: none; opacity: 0.75; font-size: 0.9em; }
.wiki-embed-note { font-style: italic; opacity: 0.8; }
img.wiki-embed-image { max-width: 100%; }
table { border-collapse: collapse; }
th, td { border: 1px solid currentColor; padding: 0.3em 0.6em; }
pre { overflow-x: auto; padding: 0.75rem; border: 1px solid currentColor; border-radius: 4px; }
.callout {
  border-left: 4px solid #888; border-radius: 4px; padding: 0.6em 1em;
  margin: 1em 0; background: rgba(128,128,128,0.08);
}
.callout-title { font-weight: 600; margin-bottom: 0.3em; }
.callout-note, .callout-info, .callout-abstract, .callout-todo { border-color: #4a90d9; }
.callout-tip, .callout-success { border-color: #2e8b57; }
.callout-warning, .callout-question { border-color: #d9a441; }
.callout-danger, .callout-failure, .callout-bug { border-color: #c0392b; }
.callout-example, .callout-quote { border-color: #8e6fce; }
.page-list, .backlinks, .history-list { list-style: none; padding-left: 0; }
.page-list li, .history-list li { padding: 0.2em 0; }
.meta { opacity: 0.65; font-size: 0.85em; }
textarea.wiki-editor {
  width: 100%; min-height: 60vh; font-family: ui-monospace, monospace;
  font-size: 0.95rem; box-sizing: border-box;
}
.wiki-toolbar { margin: 0.75rem 0; display: flex; gap: 0.6rem; }
"""


# Pinned exact version + Subresource Integrity hashes (fetched from
# https://katex.org/docs/browser, KaTeX 0.18.1) so a compromised CDN can't
# silently swap in malicious JS/CSS -- the browser refuses to run/apply
# anything that doesn't hash-match. This is the one place this project
# reaches out to an external service at *render* time (not from the
# server -- from the viewer's own browser) — a deliberate, documented
# exception to the "no external services" principle (see docs/POC_SPEC.md
# §5.3.2's Tier 3 math note): rendering LaTeX server-side without a heavy
# dependency isn't practical, and injecting these tags is genuinely a
# single `<script>`/`<link>` pair, not a JS framework or build step.
# Only included on pages that actually use math (see routers/views.py) —
# most pages pay nothing for this.
KATEX_HEAD = """
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.18.1/dist/katex.min.css"
      integrity="sha384-1vdNCNel6Tx/NQa8IR1mGOGKsbGreCkOPfbtPPnUURJ5Tu2PRVfQ/7KLZC+Pi1p1" crossorigin="anonymous">
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.18.1/dist/katex.min.js"
        integrity="sha384-ycJ6GAwiS15LoUPipwJOrWTvkUHl/YqELValBwI5I4awP1EeEQJYarj+w85ntcz7"
        crossorigin="anonymous"></script>
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.18.1/dist/contrib/auto-render.min.js"
        integrity="sha384-bjyGPfbij8/NDKJhSGZNP/khQVgtHUE5exjm4Ydllo42FwIgYsdLO2lXGmRBf5Mz" crossorigin="anonymous"
        onload="renderMathInElement(document.body);"></script>
"""


def page_shell(title: str, body: str, *, extra_head: str = "") -> str:
    """`title` is escaped here; `body`/`extra_head` are trusted HTML from the caller."""
    return f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<style>{_CSS}</style>
{extra_head}
</head>
<body>
<nav>
  <a href="/wiki">📚 All pages</a>
  <a href="/recent-changes-page">🕓 Recent changes</a>
</nav>
{body}
</body>
</html>
"""


def error_page(status_code: int, detail: str) -> str:
    return page_shell(f"Error {status_code}", f"<h1>Error {status_code}</h1><p>{escape(detail)}</p>")


def json_for_script(value: object) -> str:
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
    """
    encoded = json.dumps(value)
    return (
        encoded.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )
