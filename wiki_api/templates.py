"""Minimal HTML page shell + fragment builders for the wiki UI.

Plain f-strings, not a template engine: this is a handful of small screens
(see docs/POC_SPEC.md §5.3), and pulling in Jinja2 (or similar) for that is
more new-dependency-and-machinery than the job needs — consistent with the
"lightweight" principle driving the rest of this POC. All user-controlled
text passed into these functions must already be HTML-escaped by the caller
(or come from a trusted renderer like wiki_api.render, which escapes as
part of markdown rendering) — these functions do no escaping of their own
except where noted.

Design: system font stacks only, no webfonts — the same "no external
dependency for something this small" discipline as the rest of the POC
applies to the UI's look, not just its Python dependencies. A serif display
face (headings, wordmark) pairs with monospace for anything that's
literally version/metadata/code (page paths, `vN.N` badges, diffs) — this
project's real unit of record is a `.srcs` history file with RCS-style
dotted version numbers, not a generic "last edited 2 days ago" wiki, so
that distinction is made visible rather than smoothed over.
"""

import json
from html import escape

_SERIF = 'ui-serif, Georgia, "Iowan Old Style", "Palatino Linotype", "Times New Roman", serif'
_MONO = 'ui-monospace, "SF Mono", "Cascadia Code", "JetBrains Mono", Consolas, monospace'

_CSS = f"""
:root {{
  color-scheme: light dark;
  --bg: #F1EEE6; --bg-raised: #E7E2D6; --ink: #23241F; --ink-dim: #6B6658;
  --rule: #D8D2C2; --accent: #8A5A26; --accent-ink: #F1EEE6;
  --add: #4C7A3A; --del: #A34E36; --add-bg: rgba(76,122,58,0.12); --del-bg: rgba(163,78,54,0.12);
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #191E1B; --bg-raised: #222824; --ink: #E8E3D6; --ink-dim: #9C9686;
    --rule: #333A35; --accent: #D3A05C; --accent-ink: #191E1B;
    --add: #8FB37A; --del: #C97B62; --add-bg: rgba(143,179,122,0.14); --del-bg: rgba(201,123,98,0.14);
  }}
}}

* {{ box-sizing: border-box; }}
html {{ background: var(--bg); }}
body {{
  margin: 0; background: var(--bg); color: var(--ink);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  line-height: 1.65; -webkit-font-smoothing: antialiased;
}}

.site-header {{
  border-bottom: 1px solid var(--rule);
  padding: 0.9rem 1.5rem;
  display: flex; align-items: center; justify-content: space-between; gap: 1rem; flex-wrap: wrap;
}}
.wordmark {{
  display: inline-flex; align-items: baseline; gap: 0.55rem;
  font-family: {_SERIF}; font-size: 1.15rem; color: var(--ink); text-decoration: none;
}}
.wordmark .tag {{
  font-family: {_MONO}; font-size: 0.68rem; letter-spacing: 0.04em;
  color: var(--accent-ink); background: var(--accent); padding: 0.18em 0.5em; border-radius: 3px;
}}
.site-nav {{ display: flex; gap: 1.3rem; font-size: 0.88rem; }}
.site-nav a {{ color: var(--ink-dim); text-decoration: none; }}
.site-nav a:hover {{ color: var(--accent); }}

.page-wrap {{ max-width: 900px; margin: 0 auto; padding: 2rem 1.5rem 4rem; }}

h1, h2, h3 {{ font-family: {_SERIF}; line-height: 1.3; font-weight: 600; color: var(--ink); }}
h1 {{ font-size: 1.85rem; margin: 0 0 0.6rem; }}
h2 {{ font-size: 1.28rem; margin: 1.8rem 0 0.6rem; }}
h3 {{ font-size: 1.08rem; margin: 1.4rem 0 0.5rem; }}

a {{ color: var(--accent); transition: color 0.12s ease, border-color 0.12s ease; }}
a:focus-visible, button:focus-visible, input:focus-visible, textarea:focus-visible, summary:focus-visible {{
  outline: 2px solid var(--accent); outline-offset: 2px;
}}
@media (prefers-reduced-motion: reduce) {{ * {{ transition: none !important; }} }}

.doc-header {{
  display: flex; align-items: baseline; justify-content: space-between; gap: 1rem;
  flex-wrap: wrap; margin-bottom: 0.3rem;
}}
.doc-path {{ font-family: {_MONO}; font-size: 0.82rem; color: var(--ink-dim); word-break: break-all; }}

.version-badge {{
  display: inline-block; font-family: {_MONO}; font-size: 0.78rem; letter-spacing: 0.02em;
  color: var(--accent); border: 1px solid var(--rule); border-radius: 3px; padding: 0.08em 0.55em;
  white-space: nowrap;
}}
.version-badge.head {{ color: var(--accent-ink); background: var(--accent); border-color: var(--accent); }}
.head-tag {{
  font-family: {_MONO}; font-size: 0.66rem; letter-spacing: 0.07em; color: var(--accent);
  border: 1px solid var(--accent); border-radius: 3px; padding: 0.05em 0.4em; margin-right: 0.5em;
}}

.page-layout {{ display: grid; grid-template-columns: 1fr; gap: 2.5rem; margin-top: 1.4rem; }}
@media (min-width: 760px) {{ .page-layout {{ grid-template-columns: minmax(0, 1fr) 220px; }} }}
.page-aside h2 {{
  font-family: {_MONO}; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.06em;
  color: var(--ink-dim); font-weight: 600; margin-top: 0;
}}
article {{ max-width: 68ch; }}

.button {{
  display: inline-block; padding: 0.5em 1.1em; border: 1px solid var(--accent); border-radius: 4px;
  background: var(--accent); color: var(--accent-ink) !important; text-decoration: none; font-weight: 600;
}}
.button:hover {{ filter: brightness(1.08); }}

a.wikilink-new {{ color: var(--del); }}
a.wikilink {{ text-decoration: none; border-bottom: 1px solid var(--rule); }}
a.wikilink:hover {{ border-bottom-color: var(--accent); }}
a.wikitag {{ text-decoration: none; font-family: {_MONO}; font-size: 0.85em; color: var(--ink-dim); }}
a.wikitag:hover {{ color: var(--accent); }}
.wiki-embed-note {{ font-style: italic; color: var(--ink-dim); }}
img.wiki-embed-image {{ max-width: 100%; border-radius: 4px; }}

table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: 0.95rem; }}
th, td {{ border: 1px solid var(--rule); padding: 0.4em 0.7em; text-align: left; }}
th {{ background: var(--bg-raised); font-weight: 600; }}

pre {{
  overflow-x: auto; padding: 0.9rem 1rem; border: 1px solid var(--rule); border-radius: 5px;
  background: var(--bg-raised); font-size: 0.85rem;
}}
code {{ font-family: {_MONO}; }}
:not(pre) > code {{ background: var(--bg-raised); padding: 0.1em 0.35em; border-radius: 3px; font-size: 0.88em; }}

.callout {{
  border-left: 3px solid var(--rule); border-radius: 4px; padding: 0.7em 1em; margin: 1.1em 0;
  background: var(--bg-raised);
}}
.callout-title {{ font-weight: 600; margin-bottom: 0.35em; display: flex; align-items: center; gap: 0.5em; }}
.callout-body > :last-child {{ margin-bottom: 0; }}
.callout-note .callout-title::before, .callout-info .callout-title::before,
.callout-abstract .callout-title::before, .callout-todo .callout-title::before {{ content: "○"; color: #4a90d9; }}
.callout-tip .callout-title::before, .callout-success .callout-title::before {{ content: "✓"; color: var(--add); }}
.callout-warning .callout-title::before, .callout-question .callout-title::before {{ content: "△"; color: #c99a3a; }}
.callout-danger .callout-title::before, .callout-failure .callout-title::before,
.callout-bug .callout-title::before {{ content: "✕"; color: var(--del); }}
.callout-example .callout-title::before, .callout-quote .callout-title::before {{ content: "❝"; color: #8e6fce; }}
.callout-note {{ border-color: #4a90d9; }}
.callout-tip, .callout-success {{ border-color: var(--add); }}
.callout-warning, .callout-question {{ border-color: #c99a3a; }}
.callout-danger, .callout-failure, .callout-bug {{ border-color: var(--del); }}
.callout-example, .callout-quote {{ border-color: #8e6fce; }}
details.callout summary {{ cursor: pointer; list-style: none; }}
details.callout summary::-webkit-details-marker {{ display: none; }}
details.callout summary::marker {{ content: ""; }}
details.callout summary::before {{ content: "▸ "; color: var(--ink-dim); font-size: 0.8em; }}
details.callout[open] summary::before {{ content: "▾ "; }}

.page-list, .backlinks {{ list-style: none; padding-left: 0; margin: 1rem 0; }}
.page-list li {{
  display: flex; align-items: baseline; gap: 0.6rem; flex-wrap: wrap;
  padding: 0.5em 0; border-bottom: 1px solid var(--rule);
}}
.page-list li:last-child {{ border-bottom: none; }}
.backlinks li {{ padding: 0.25em 0; }}
.meta {{ color: var(--ink-dim); font-size: 0.85em; font-family: {_MONO}; }}
.empty-state {{ color: var(--ink-dim); font-style: italic; }}

.delta-spine {{ list-style: none; padding: 0; margin: 1.2rem 0; position: relative; }}
.delta-spine::before {{
  content: ""; position: absolute; left: 0.42rem; top: 0.7rem; bottom: 0.7rem;
  width: 1px; background: var(--rule);
}}
.delta-node {{
  position: relative; padding: 0.55rem 0 0.55rem 1.6rem; opacity: calc(1 - var(--fade, 0));
  display: flex; align-items: baseline; gap: 0.6rem; flex-wrap: wrap;
}}
.delta-node::before {{
  content: ""; position: absolute; left: 0; top: 0.95rem; width: 7px; height: 7px;
  border-radius: 50%; background: var(--accent); box-shadow: 0 0 0 3px var(--bg);
}}
.delta-meta {{ color: var(--ink-dim); font-size: 0.88rem; }}

.diff-form {{
  display: flex; gap: 0.8rem; align-items: center; margin: 1.2rem 0; font-size: 0.88rem;
  color: var(--ink-dim); flex-wrap: wrap;
}}
.diff-form input {{
  width: 5rem; font-family: {_MONO}; padding: 0.35em 0.5em; border: 1px solid var(--rule);
  border-radius: 4px; background: var(--bg); color: var(--ink);
}}
.diff-form button {{
  padding: 0.4em 0.9em; border: 1px solid var(--rule); border-radius: 4px; background: var(--bg-raised);
  color: var(--ink); cursor: pointer; font-family: inherit;
}}
.diff-form button:hover {{ border-color: var(--accent); color: var(--accent); }}

.diff-view {{ font-family: {_MONO}; font-size: 0.85rem; line-height: 1.5; }}
.diff-add {{ display: block; background: var(--add-bg); color: var(--add); padding: 0 0.4em; margin: 0 -0.4em; }}
.diff-del {{ display: block; background: var(--del-bg); color: var(--del); padding: 0 0.4em; margin: 0 -0.4em; }}
.diff-hunk {{ display: block; color: var(--ink-dim); }}

textarea.wiki-editor {{
  width: 100%; min-height: 60vh; box-sizing: border-box; font-family: {_MONO}; font-size: 0.92rem;
  line-height: 1.6; padding: 1rem; border: 1px solid var(--rule); border-radius: 5px;
  background: var(--bg-raised); color: var(--ink); resize: vertical;
}}
.wiki-toolbar {{ margin: 0.9rem 0; display: flex; gap: 0.6rem; align-items: center; flex-wrap: wrap; }}
.wiki-toolbar input[type="text"] {{
  flex: 1; min-width: 12rem; padding: 0.5em 0.7em; border: 1px solid var(--rule); border-radius: 4px;
  background: var(--bg); color: var(--ink); font-family: inherit;
}}
.wiki-toolbar button {{
  padding: 0.5em 1.1em; border: 1px solid var(--accent); border-radius: 4px;
  background: var(--accent); color: var(--accent-ink); font-weight: 600; cursor: pointer;
}}
.wiki-toolbar button:hover {{ filter: brightness(1.08); }}
.wiki-toolbar a {{ color: var(--ink-dim); text-decoration: none; }}
.wiki-toolbar a:hover {{ color: var(--accent); }}

.wiki-graph {{
  width: 100%; height: 560px; display: block; touch-action: none;
  border: 1px solid var(--rule); border-radius: 5px; background: var(--bg-raised);
}}
.graph-edge {{ stroke: var(--rule); stroke-width: 1; }}
.graph-node circle {{ fill: var(--accent); stroke: var(--bg-raised); stroke-width: 2; }}
.graph-node:hover circle {{ filter: brightness(1.15); }}
.graph-node-unresolved circle {{ fill: none; stroke: var(--del); stroke-width: 1.4; stroke-dasharray: 2 2; }}
.graph-label {{
  font-family: {_MONO}; font-size: 9px; fill: var(--ink-dim); pointer-events: none;
}}
.graph-node-unresolved .graph-label {{ fill: var(--del); }}
.graph-legend {{ display: flex; gap: 1.3rem; margin: 0.7rem 0 1.2rem; font-size: 0.82rem; color: var(--ink-dim); }}
.graph-legend span {{ display: inline-flex; align-items: center; gap: 0.4em; }}
.graph-legend .dot {{ width: 8px; height: 8px; border-radius: 50%; background: var(--accent); display: inline-block; }}
.graph-legend .dot.unresolved {{
  background: none; border: 1.4px dashed var(--del); box-sizing: border-box;
}}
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
<header class="site-header">
  <a class="wordmark" href="/wiki"><span class="tag">.srcs</span> wiki</a>
  <nav class="site-nav">
    <a href="/wiki">All pages</a>
    <a href="/recent-changes-page">Recent changes</a>
    <a href="/graph-page">Graph</a>
  </nav>
</header>
<div class="page-wrap">
{body}
</div>
</body>
</html>
"""


def error_page(status_code: int, detail: str) -> str:
    return page_shell(f"Error {status_code}", f"<h1>Error {status_code}</h1><p>{escape(detail)}</p>")


def version_badge(version: str, *, head: bool = False) -> str:
    css_class = "version-badge head" if head else "version-badge"
    return f'<span class="{css_class}">v{escape(version)}</span>'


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
