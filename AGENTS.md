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
```

## Layout

| Path | Role |
|---|---|
| `wiki_api/markup.py` | Pure functions: frontmatter/wikilink/tag extraction, path resolution. No mistune dependency — keep it that way. |
| `wiki_api/render.py` | Builds the mistune `Markdown` pipeline: plugin registration order matters (see its own comments — heading IDs must claim contested slugs before block references). |
| `wiki_api/callout.py`, `wiki_api/blockref.py` | Custom mistune grammar plugins (Obsidian callouts, block references). Both required real `md.block.register()`-level work, not regex post-processing on rendered HTML — see their module docstrings for why. |
| `wiki_api/templating.py` | Jinja2 environment: autoescape on, `StrictUndefined`, the `urlpath`/`format_date` filters, and `json_for_script`. The only four `Markup(...)` calls in the codebase live here — each one is a trust boundary with a `# noqa: S704` explaining itself. |
| `wiki_api/templates/` | Jinja2 templates: `base.html` (shell), `_macros.html` (shared fragments), one per screen, plus `wiki.css` and `js/*.js` inlined verbatim. Views pass **data**, never HTML — if you find yourself building a tag in Python, it belongs in a template or a macro. |
| `wiki_api/storage/base.py` | `WikiStorage` abstract interface. |
| `wiki_api/storage/local.py` | The only implementation, and the **only place this codebase imports SimpleRCS** (`from simple_rcs.simple_rcs import SimpleRCS`). |
| `wiki_api/routers/pages.py` | JSON CRUD API (`/pages`). |
| `wiki_api/routers/wiki.py` | Wiki-wide JSON (`/recent-changes`, `/graph`). |
| `wiki_api/routers/views.py` | Server-rendered HTML (`/wiki/*`). Route registration order matters — see its module docstring (suffix routes before the greedy bare route). |
| `docs/SPEC.md` | Design rationale — why no persisted index for backlinks/recent-changes/graph, tier breakdown for Obsidian markdown features, non-functional requirements. |

## Conventions

- **No persisted index, ever, without a real justification.** Backlinks,
  recent-changes, and the link graph are all computed on the fly by scanning
  every page per request (see `docs/SPEC.md` §4). This is a deliberate
  YAGNI-until-it-hurts choice for this scale — don't "fix" it by adding a
  cache/index without discussing the tradeoff first.
- **SimpleRCS is the only version-control mechanism.** Don't add a second log
  format (DB table, jsonl, etc.) for anything history-shaped.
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
  A `^block-id` at the end of a bullet point renders as literal visible text.
- **`renderer.register()` silently no-ops for token types `HTMLRenderer`
  already defines a method for** (e.g. `paragraph`) — `BaseRenderer._get_method`
  always prefers the native class method. That's why `blockref.py` subclasses
  `HTMLRenderer` instead of using the usual plugin-registration pattern.
- A GFM table cell containing a wikilink with a display pipe needs the pipe
  escaped (`[[page#Heading\|display]]`) or the table parser splits the cell
  there first.
- XSS: any value embedded in an inline `<script>` block must go through
  `templates.json_for_script()`, not `json.dumps()` alone — a raw `</script>`
  substring in user content (e.g. a page path) closes the script tag early
  regardless of JS string-escaping. See that function's docstring.
