# AGENTS.md

Guidance for AI coding agents working on this repository.

## What this is

A file-system-backed, Obsidian-style wiki. FastAPI + mistune (markdown) on top
of [SimpleRCS](https://github.com/FutureworkLabCorp/SimpleRCS) for version
control — no other database. Python >= 3.13, environment managed by `uv`.
Grew out of a POC (`GPC-188`) in the SimpleRCS repo; split into this standalone
project once the wiki itself was feature-complete.

## Commands

```bash
uv sync
uv run pytest tests/ -v                        # full suite — must stay green
uv run ruff check . && uv run ruff format --check .
WIKI_ROOT=./wiki_data uv run python -m uvicorn wiki_api.main:app --reload
docker compose up -d --build                   # containerised; see compose.yaml
```

## Layout

| Path | Role |
|---|---|
| `wiki_api/markup.py` | Pure functions: frontmatter/wikilink/tag/alias extraction, path resolution. Builds no mistune pipeline and renders nothing — keep it that way. It does import mistune's own pattern constants (`BLOCK_TAGS`/`PRE_TAGS`, `INLINE_MATH_PATTERN`) at module scope rather than hand-copying them, precisely so the extractors cannot drift from the renderer; this line used to say "no mistune dependency", which stopped being true when those imports landed. |
| `wiki_api/render.py` | Builds the mistune `Markdown` pipeline: plugin registration order matters (see its own comments — heading IDs must claim contested slugs before block references). |
| `wiki_api/callout.py`, `wiki_api/blockref.py` | Custom mistune grammar plugins (Obsidian callouts, block references). Both required real `md.block.register()`-level work, not regex post-processing on rendered HTML — see their module docstrings for why. |
| `wiki_api/office.py` | Reads `.xlsx`/`.docx` into dataclasses for `_macros.html` to render. **Stdlib only** (`zipfile` + `xml.etree`) and **data, never HTML** — that is one decision, not two: the converter libraries all return an HTML *string*, which would have to reach a template unescaped and become the first such string in this codebase derived from an attacker-controllable binary. Returning data instead means Jinja's autoescape handles a hostile cell for free, and the feature adds no new trust boundary in Python or in a template. Hostile input is the design constraint (this parses an unauthenticated GET's file in the one process that serves the wiki): nothing is ever `read()` whole, a part that declares a DTD is refused before expat sees it, and every failure is one `OfficePreviewError` the route turns into a "cannot preview" panel. See its module docstring. An `.xlsx` renders as a *sheet*, not a table: sheet tabs, an A/B/C header row and the file's own (sparse) row numbers, both frozen with `position: sticky`. Two things follow. `Sheet.rows` is `list[Row]` and `Row` carries `number` and `padding` — the file's row number, because a `1..N` gutter names the wrong cell the moment a sheet has an empty row in it, and the padding because a `rowspan` from above occupies a grid column without putting a cell in it, so `sum(colspan)` is not a row's width. And the display budget is **workbook-wide** (`_MAX_CELLS`), not per sheet: the per-sheet caps multiplied, and raising them alone took a four-big-sheet synthetic from 24,000 cells to 200,000 (measured, 145 ms → 1,346 ms, 467 KB → 3.98 MB). `_MIN_SHEET_CELLS` is the reserve that stops an enormous first sheet from leaving tab 4 empty. **Its unit is `office.grid_cells()` — `rows × columns`, what the macro LAYS OUT — and that is the whole of the "the worst case is unchanged by construction" claim.** Spent in any other unit the claim is false and nothing notices: it was first charged `len(cells)` off each `<row>` while the macro emits `len(row.cells) + row.padding`, so a ragged sheet (one 40-column row, then 899 one-cell rows) paid 900 and rendered 35,960, and four of them rendered 160,000 cells out of a 34,626-byte attachment with every sheet reporting itself complete. This module has now had **four** rounds of one bug class — *a quantity the file declares is trusted, or the budget's unit is not the output's unit* — so the guard is one named invariant with one parametrized test (`test_the_grid_the_fragment_emits_is_the_grid_the_budget_counted`, and `_HOSTILE_SHEETS` beside it is where the next shape goes), not a fifth point fix. Every count read out of a file is bounded at the sheet's real address space: `_CELL_REF_RE` for a cell reference, `_ROW_REF_RE`/`_MAX_ROW_NUMBER` for `<row r>` (a bare `int()` is not a bound — it refuses only above CPython's 4,300-digit limit, and 4,000-digit row numbers turned a 31 KB attachment into a 16 MB response), `_MAX_COLUMNS` for a Word `<w:gridSpan>`. The *number* of `<mergeCell>` elements is one too — `_merge_map()` bounds what each merge costs, but 140,000 of them are 9 KB zipped and were 341 ms and 54 MB of parsed tree before `_collect_merge()` stopped the read at the window budget. And an index the file declares is checked against what it indexes: `strings[-1]` is not an error in Python, it is the LAST shared string, so `<c t="s"><v>-1</v></c>` used to show a value from the other end of the workbook in a cell that holds nothing. |
| `wiki_api/templating.py` | Jinja2 environment: autoescape on, `StrictUndefined`, the `urlpath`/`format_date` filters, and `json_for_script`. **Every `Markup(...)` call in the codebase lives here**, and each carries a `# noqa: S704` explaining itself — `Markup` is the one way a string reaches a template unescaped, so each one is XSS argued away rather than prevented. Enforced by `test_every_markup_call_is_a_declared_trust_boundary`, not by counting: this line used to say "the only four" and there were six, because the number rots every time a static asset is added while the property does not. The templates carry the other half of the same boundary — Jinja's `\|safe` is `Markup` under another name, and `view_page.html` uses it twice (`content_html`, each TOC `item.text`), each argued in the comment directly above it. That guard walks `wiki_api/**/*.py` for `Markup(` and so sees neither of the other two halves; both now have guards of their own. `test_every_safe_filter_in_a_template_is_argued_for` (round 47) requires a `{# ... #}` comment naming any new `{{ x\|safe }}` — this line used to say a third one could only be argued in review, which stopped being true then. `test_every_html_sink_in_the_page_scripts_is_declared` (2026-08-26) is the JS half: an `innerHTML =` in `templates/js/*.js` is the same boundary again, and there is exactly one, in `office_preview.js`, assigned this server's own autoescaped fragment. (The `\|` escapes are this table's own gotcha below — an unescaped pipe in a cell kills the whole table.) |
| `wiki_api/templates/_macros.html` | `office_cells` (Word tables) and `office_grid` (spreadsheets) are deliberately **two macros**, not one: a Word table has no column letters, no sheet row numbers and wants its text to wrap rather than be clipped to a uniform column width. `office_cells` is shared by `office_document`'s `table` block and must stay as it is. |
| `wiki_api/templates/` | Jinja2 templates: `base.html` (shell), `_macros.html` (shared fragments), one per screen, plus `wiki.css` and `js/*.js` inlined verbatim. Views pass **data**, never HTML — if you find yourself building a tag in Python, it belongs in a template or a macro. |
| `wiki_api/storage/base.py` | `WikiStorage` abstract interface. |
| `wiki_api/storage/local.py` | The only implementation, and the **only place this codebase imports SimpleRCS** (`from simple_rcs.simple_rcs import SimpleRCS`). |
| `wiki_api/routers/pages.py` | JSON CRUD API (`/pages`). |
| `wiki_api/routers/wiki.py` | Wiki-wide JSON (`/recent-changes`, `/graph`, `/search`, `/check-links`, `/orphan-assets`, `/ambiguous-targets`, `/external-changes`, `/reconcile`). |
| `wiki_api/routers/assets.py` | Serves attachments (`GET /assets/*`) and previews the two Office kinds (`GET /assets/*/preview`, an HTML **fragment** for the dialog in `view_page.html`; the suffix route is registered before the greedy one). Its extension allowlist IS `markup.EMBEDDABLE_EXTENSIONS`, not a second copy — a file this app cannot display has no reason to be downloadable from an *embed* route either (`docs/SPEC.md` §4.10 D5). `.xlsx`/`.docx` joined that set on 2026-08-26 without splitting it, because the test was always "can this app show it" and `office.py` made the answer yes — D5's amendment is the argument, including why `SERVABLE_EXTENSIONS` is still unbuilt. Those two, and **only** those two, are served with `Content-Disposition: attachment`: that header is what tells a browser not to render a response where it was requested, so putting it on the other four kinds would blank every image embed in the wiki. |
| `wiki_api/routers/views.py` | Server-rendered HTML (`/wiki/*`). Route registration order matters — see its module docstring (suffix routes before the greedy bare route). |
| `wiki_api/mcp_server.py` | MCP surface for AI agents, mounted at `/mcp` **only** when `WIKI_MCP_TOKEN` is set. A **thin adapter** — every tool delegates to a `WikiStorage` method. Its writing conventions (`INSTRUCTIONS`) are the deployed copy of this wiki's markup rules; keep them in sync with `docs/SPEC.md` §5.3.2. The mount itself lives in `main.mount_mcp` so the end-to-end tests drive the real wiring, not a copy of it. |
| `docs/SPEC.md` | Design rationale — why no persisted index for backlinks/recent-changes/graph, tier breakdown for Obsidian markdown features, non-functional requirements. |

## Conventions

- **No persisted index, ever, without a real justification.** Backlinks,
  recent-changes, and the link graph are all computed on the fly by scanning
  every page per request (see `docs/SPEC.md` §4). This is a deliberate
  YAGNI-until-it-hurts choice for this scale — don't "fix" it by adding a
  cache/index without discussing the tradeoff first.
- **SimpleRCS is the only version-control mechanism.** Don't add a second log
  format (DB table, jsonl, etc.) for anything history-shaped.
- **No unconditional write on the MCP surface.** Every write tool is either
  create-only (`If-None-Match: *`) or requires the caller's `base_version`
  (`If-Match`). A tool that writes without one lets an agent working from a
  stale read silently discard someone else's edit — `tests/test_mcp_server.py`
  has a test that fails if a new write tool appears without being classified.
- **Lightweight by construction.** No JS framework, no build step, no extra
  DB/cache server. New Python dependencies need a real reason (see
  `docs/SPEC.md` for the research trail behind existing choices — mistune vs
  `markdown`+`pymdown-extensions`, etc.).
- Commit messages: Conventional Commits, technical, no restating the diff.

## Gotchas

- **Mistune plugin priority is not always what `register(before=...)` implies.**
  List-item lazy-continuation, in particular, is decided by a *private*
  mistune function (`list_parser._get_list_break_rules`) with a hardcoded
  rule-name list that ignores custom-registered rules entirely — this broke
  callouts placed directly after a list until `callout.py` patched it. If a
  custom block type behaves oddly only in specific surrounding contexts
  (inside a list, right after a list, inside a blockquote), suspect a similar
  hardcoded rule list in mistune's internals before assuming your plugin is
  wrong.
- **Callout titles are not inline-parsed** — `> [!note] \`code\`` renders the
  backticks literally, not as `<code>`. Don't put markdown syntax in a
  callout's title line; put it in the body.
- **Block references only attach to paragraphs**, not tight-list items (no
  `<p>` wrapper exists to hang an `id` on — see `blockref.py`'s docstring).
  A `^block-id` at the end of a *tight*-list bullet renders as literal
  visible text; in a loose list (blank lines between the items) that item's
  content is a paragraph, so the marker is consumed and the id assigned
  like anywhere else.
- **`renderer.register()` silently no-ops for token types `HTMLRenderer`
  already defines a method for** (e.g. `paragraph`) — `BaseRenderer._get_method`
  always prefers the native class method. That's why `blockref.py` subclasses
  `HTMLRenderer` instead of using the usual plugin-registration pattern.
- **An unescaped `|` inside a GFM table cell kills the whole table**, not
  just that cell — the block renders as a paragraph of literal pipes, so the
  symptom you see is "my table disappeared", not "my cell got split"
  (measured; an earlier version of this note said the latter). A wikilink's
  display pipe is the usual way to hit it: write
  `[[page#Heading\|display]]`. It is not wikilink-specific — any content
  pipe does it.
- XSS: any value embedded in an inline `<script>` block must go through
  `templates.json_for_script()`, not `json.dumps()` alone — a raw `</script>`
  substring in user content (e.g. a page path) closes the script tag early
  regardless of JS string-escaping. See that function's docstring.
- **`markup.AliasIndex` is a thunk, and that is load-bearing.** Frontmatter
  `aliases:` resolution needs every page's frontmatter, so passing the index
  eagerly would put a wiki-wide read on the page-render path for a fallback
  that almost never fires (`resolve_target_path` tries the filename index
  first). Callers pass a memoized zero-arg callable; `None` means
  "filename-only", the exact pre-alias behaviour. Don't "simplify" it to a
  plain dict — see `docs/SPEC.md` §8 for why that also settles the caching
  question that entry left open.
- **`get_backlinks()` excludes its own target page from the content it
  scans**, so anything that needs the target's *own* frontmatter (aliases,
  today) has to read it separately — see `_own_content_for_alias_index`.
  Unit tests missed this; an end-to-end check caught it.
- **Capability goes in the storage layer, not in `mcp_server.py`.** `search`
  and `unresolved_links` were first written inside the MCP module, which
  meant an AI agent could search this wiki and a person with a browser could
  not — the web UI had no search at all. `WikiStorage` is where the HTML
  views, the JSON API and the MCP tools all reach it. What legitimately
  belongs in the MCP module is only what is specific to talking to a model:
  `INSTRUCTIONS`, tool descriptions, and the create/update split. If a new
  tool there contains logic rather than a delegation, it is in the wrong file.
- **A write that would destroy existing content needs a precondition.**
  `PUT`/`DELETE` on a page that already exists returns **428** (RFC 6585 §3)
  without `If-Match`/`If-None-Match`; creating a page that doesn't exist is
  unaffected. Enforced in `write_page`/`delete_page` against the same atomic
  under-the-lock existence check the precondition logic already uses — not in
  the router, where it would be a TOCTOU. Policy (`require_write_preconditions`,
  default on) lives in `Settings`; storage defaults it off and stays a
  mechanism. Tests that specifically exercise unconditional writes use the
  `permissive_client` fixture.
- **Never build `mcp.streamable_http_app()` without passing
  `transport_security`.** Left to its default (`host="127.0.0.1"`) the SDK
  auto-enables DNS-rebinding protection scoped to localhost, and every
  request to a wiki served on a real hostname is answered **421**. A smoke
  test against 127.0.0.1 cannot see this — `main.mount_mcp` always passes
  explicit settings, and `tests/test_mcp_server.py` pins the hostname case.
- **One worker, one process, per `WIKI_ROOT`.** `LocalFileStorage`'s per-page
  lock table lives on the instance and is memoized per process
  (`dependencies.py`), so `uvicorn --workers N` or a second replica sharing a
  volume leaves concurrent writes to the same page racing with no lock
  between them. The Dockerfile and `compose.yaml` both say so at the point
  where someone would otherwise add one.
- **`.dockerignore` is a whitelist** (`*` then `!`-allow). A blacklist is how
  `.env` gets baked into a layer the next time someone adds a secret file and
  doesn't think to come back to it.
- **The extractors must agree with the renderer about code.** mistune gives
  code precedence over every inline rule, so `` `[[Link]]` `` renders as
  literal text — `markup._mask_code()` is what keeps `extract_wikilinks()`
  and `extract_tags()` from counting it as a real link/tag anyway. Before
  it, a page documenting this wiki's own syntax injected phantom "missing
  pages" into the link graph. Indented 4-space code blocks are masked too,
  by `_mask_indented_code_blocks()`. This note used to say they deliberately
  were not, because telling one from list continuation needs block context
  this module doesn't have and guessing wrong drops a real link, which is
  worse — that constraint still holds and is how the function is written
  rather than a reason to skip it: it masks strictly less than CommonMark
  (never inside an open list, never without a preceding blank line), so
  where it is wrong it leaves a visible phantom instead of deleting a real
  link.
- **`wiki.css`'s global `table { display: block; overflow-x: auto }` silently
  breaks `position: sticky` inside any table.** That rule is the article's own
  "a wide table must not blow out the page grid" trick, and it makes every
  `<table>` its **own scroll container** — so a sticky `<th>` resolves against
  the table instead of against the wrapper you meant it to freeze inside, and
  scrolling the wrapper carries the whole table (header included) away.
  Measured on the spreadsheet grid before the fix: after scrolling the pane to
  (700, 900) the frozen header sat 899px above the top of the pane, i.e.
  exactly as far as if nothing were sticky at all. `table.office-grid` and
  `table.office-table` both reset it with `display: table` (and the grid also
  needs `overflow: visible`). The symptom is "sticky just doesn't work", with
  a correct `position: sticky` in the computed style — check the ancestors'
  `overflow` before suspecting the sticky rule.
- **`[hidden]` loses to any author rule that sets `display`.** The UA sheet's
  `[hidden] { display: none }` is an author-vs-UA question, not a specificity
  one, so `.office-tabs { display: flex }` kept a `hidden` tab strip on screen.
  Anything in `wiki.css` that ships `hidden` in the markup and is revealed by
  script needs its own `[hidden]` rule next to the `display` that shadows it.
- **`slugify_heading()` is shared by heading ids and `[[Page#Heading]]`
  targets on purpose** — change one behaviour and you change both, which is
  the point. It reduces a wikilink to its visible text first; without that,
  `### [[#D1. Title|D1]]. Title` (this wiki's own house style) produced
  `d1-titled1-title` while links to it slugified to `d1-title`, silently
  killing every such anchor across ~110 imported pages.
