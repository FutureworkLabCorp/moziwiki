# Vendored front-end libraries

Self-hosted, not CDN-loaded — keeps the "no external services" principle
intact for the *server*: it's the app's own asset, served from the same
process, not a viewer-browser round-trip to a third party the way
`templates/katex_head.html`'s KaTeX CDN reference is (that one's a documented,
scoped exception; see its docstring). Files here are committed as-is
(no build step to regenerate them) and served at `/static/vendor/<file>`
via the `StaticFiles` mount in `wiki_api/main.py`.

To upgrade a file: re-download, replace it, update the row below. There's
no lockfile for these — this table *is* the provenance record.

| File | Version | Source | SHA-384 (base64) |
|---|---|---|---|
| `cytoscape.min.js` | 3.31.0 | https://unpkg.com/cytoscape@3.31.0/dist/cytoscape.min.js | `a3lAgs3eLbtOvHHmZ2OzDl67flt1FwKNRXeA3LxrXdFQif6oD5pbrqYSg9x+GWG0` |
| `mermaid.min.js` | 11.16.1 | https://unpkg.com/mermaid@11.16.1/dist/mermaid.min.js | `aBQXj4hK6Jm05i7aQAsUV3bLdSUrHX1BGYfMB0166TtWt/RRaw+h0Eelme9OCOvy` |

## Notes

`mermaid.min.js` is **3.5 MB** — by far the largest thing this app can send a
browser, and roughly nine times `cytoscape.min.js`. That is why it is loaded
strictly per-page: `view_page` sets `needs_mermaid` only when the rendered
article actually contains a `<pre class="mermaid">` block (see
`routers/views.py` and `templates/view_page.html`), exactly like the KaTeX
gate next to it. A page with no diagrams pays nothing. Keep that gate — a
wiki-wide unconditional include would make every page load punishingly slow
for no benefit.

The file is the plain IIFE build (it assigns `globalThis.mermaid` on its last
line), not the ESM entry point, so an ordinary `<script src>` tag is enough
and no `type="module"` / import map is involved.
