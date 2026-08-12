# Vendored front-end libraries

Self-hosted, not CDN-loaded — keeps the "no external services" principle
intact for the *server*: it's the app's own asset, served from the same
process, not a viewer-browser round-trip to a third party the way
`templates.KATEX_HEAD`'s KaTeX CDN reference is (that one's a documented,
scoped exception; see its docstring). Files here are committed as-is
(no build step to regenerate them) and served at `/static/vendor/<file>`
via the `StaticFiles` mount in `wiki_api/main.py`.

To upgrade a file: re-download, replace it, update the row below. There's
no lockfile for these — this table *is* the provenance record.

| File | Version | Source | SHA-384 (base64) |
|---|---|---|---|
| `cytoscape.min.js` | 3.31.0 | https://unpkg.com/cytoscape@3.31.0/dist/cytoscape.min.js | `a3lAgs3eLbtOvHHmZ2OzDl67flt1FwKNRXeA3LxrXdFQif6oD5pbrqYSg9x+GWG0` |
