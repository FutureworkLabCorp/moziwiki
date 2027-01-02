# AGENTS.md

Guidance for AI coding agents working on this repository.

## What this is

A file-system-backed, Obsidian-style wiki. FastAPI + mistune (markdown) on top
of [SimpleRCS](https://github.com/wkpark/SimpleRCS) for version
control — no other database. Python >= 3.11 (the image runs 3.13), environment managed by `uv`.
mingi built it on SimpleRCS; it became a project of its own once the wiki was
feature-complete, and was renamed from `simplercs-wiki` later.

## Commands

```bash
uv sync
uv run pytest tests/ -v                        # full suite — must stay green
uv run ruff check . && uv run ruff format --check .
uv run mypy                                    # defaults, not strict; CI runs all of these
WIKI_ROOT=./wiki_data uv run python -m uvicorn moziwiki.main:app --reload
docker compose up -d --build                   # containerised; see compose.yaml
```

## Releasing to PyPI

1. Raise `__version__` in `src/moziwiki/moziwiki/__init__.py` and merge that to `main`.
2. Publish a GitHub release with that version and a `v` as its tag: `gh release create v0.1.1 --generate-notes`.

`.github/workflows/publish.yml` builds the package, installs it, checks that it serves a page and uploads it. It stops
when tag and version differ. PyPI never takes a version twice, not even a deleted one. Its project page is
`src/moziwiki/README.md`. No token is used: PyPI trusts this repository's `publish.yml` (a trusted publisher, set in
the project's settings there), so renaming the repository or that file stops the upload until it is changed. To check before a release: `rm -rf dist && uv build && uvx twine check --strict dist/*`.

## Layout

The package is `src/moziwiki/moziwiki/`; every `moziwiki/...` path below starts in `src/moziwiki/`.

| Path | Role |
|---|---|
| `moziwiki/__main__.py` | The `moziwiki` command: sets `WIKI_ROOT` and runs `main.py` under uvicorn, one worker. |
| `moziwiki/markup.py` | Pure functions: frontmatter/wikilink/tag/alias extraction, path resolution. Builds no mistune pipeline and renders nothing — keep it that way. It does import mistune's own pattern constants at module scope rather than hand-copying them, precisely so the extractors cannot drift from the renderer; this line used to say "no mistune dependency", which stopped being true when those imports landed. **The claim is that property, not a list of the constants** — the list said `BLOCK_TAGS`/`PRE_TAGS` and `INLINE_MATH_PATTERN` until round 48 added a third, `INLINE_HTML` from `mistune.inline_parser`, which is what makes an HTML comment, PI, declaration or CDATA opaque to the extractors and closed the `<!-- [[Link]] #tag -->` phantom. `markup.py`'s own import block is the enumerated copy and is the one that cannot rot. |
| `moziwiki/render.py` | Builds the mistune `Markdown` pipeline: plugin registration order matters (see its own comments — heading IDs must claim contested slugs before block references). |
| `moziwiki/render_diff.py` | Marks what changed between two versions inside the rendered page (`?action=diff`). Works on `render.py`'s HTML and knows its elements, so a new block element there needs a look at `_LEAF`/`_BOX` here. |
| `moziwiki/plugins.py`, `moziwiki/plugin/` | Plugins: one file each, called by its name (`docs/SPEC.md` §4.17). They build HTML with `Markup("...").format(value)`, which escapes the value; never `Markup(value)`. The header's search asks two of them, `/wiki?action=titlesearch` and `fullsearch` (§3). `PageTree` is the page list in the right column of every screen: templates call plugins with `{{ macro("Name", "args") }}` (§4.18). |
| `moziwiki/titles.py` | Finds pages by name for the plugin `TitleSearch`, Hangul initials and half-typed syllables included. Works on the list of paths and opens no page. |
| `moziwiki/callout.py`, `moziwiki/blockref.py` | Custom mistune grammar plugins (Obsidian callouts, block references). Both required real `md.block.register()`-level work, not regex post-processing on rendered HTML — see their module docstrings for why. |
| `moziwiki/office.py` | Reads `.xlsx`/`.docx` into dataclasses for `_macros.html` to render. **Stdlib only** (`zipfile` + `xml.etree`) and **data, never HTML** — that is one decision, not two: the converter libraries all return an HTML *string*, which would have to reach a template unescaped and become the first such string in this codebase derived from an attacker-controllable binary. Returning data instead means Jinja's autoescape handles a hostile cell for free, and the feature adds no new trust boundary in Python or in a template. Hostile input is the design constraint (this parses an unauthenticated GET's file in the one process that serves the wiki): nothing is ever `read()` whole, a part that declares a DTD is refused before expat sees it, and every failure is one `OfficePreviewError` the route turns into a "cannot preview" panel. See its module docstring. An `.xlsx` renders as a *sheet*, not a table: sheet tabs, an A/B/C header row and the file's own (sparse) row numbers, both frozen with `position: sticky`. Two things follow. `Sheet.rows` is `list[Row]` and `Row` carries `number` and `padding` — the file's row number, because a `1..N` gutter names the wrong cell the moment a sheet has an empty row in it, and the padding because a `rowspan` from above occupies a grid column without putting a cell in it, so `sum(colspan)` is not a row's width. And the display budget is **workbook-wide** (`_MAX_CELLS`), not per sheet: the per-sheet caps multiplied, and raising them alone took a four-big-sheet synthetic from 24,000 cells to 200,000 (measured, 145 ms → 1,346 ms, 467 KB → 3.98 MB). `_MIN_SHEET_CELLS` is the reserve that stops an enormous first sheet from leaving tab 4 empty. **Its unit is `office.grid_cells()` — `rows × columns`, what the macro LAYS OUT — and that is the whole of the "the worst case is unchanged by construction" claim.** Spent in any other unit the claim is false and nothing notices: it was first charged `len(cells)` off each `<row>` while the macro emits `len(row.cells) + row.padding`, so a ragged sheet (one 40-column row, then 899 one-cell rows) paid 900 and rendered 35,960, and four of them rendered 160,000 cells out of a 34,626-byte attachment with every sheet reporting itself complete. This module keeps having one bug class — *a quantity the file declares is trusted, or the budget's unit is not the output's unit, or the bound is applied after its cost is paid* (three shapes; the third is described under the document half below, where the eighth round landed) — so the guard is one named invariant with one parametrized test (`test_the_grid_the_fragment_emits_is_the_grid_the_budget_counted`, and `_HOSTILE_SHEETS` beside it is where the next shape goes), not a point fix per round. **This sentence carried a running COUNT of those rounds until 2026-08-27, and the count is the part that rotted**: it said "four" and a fifth point fix would have been the fix, in a round that added two more here alone — `_MAX_GRID_TEXT`, the workbook-wide cell-TEXT budget and the grid's first bound on COST rather than on area (`_MAX_CELLS` x `_MAX_TEXT` is 48 MB and nothing counted the product: one 2,000-character shared string referenced by 24,000 cells rendered a **48,250,816-byte** fragment out of a 48,907-byte attachment with every clause of the invariant green and `notes` reporting the workbook shown whole), and `_INDEX_BYTE_LIMIT`, because the three workbook index parts are read before any display budget exists to bound them. **There is NO running count anywhere, and this line pointed at one for a round**: it said the count lives in `office.py` beside the fix it counts, and it does not — most caps carry no ordinal at all, and the handful of comments that do carry one each froze at the round it was written in, so a reader who follows the pointer to find how often this class has landed reads a number that stopped moving rounds ago. **This sentence then NAMED those comments, and two of the three names were wrong the day they were written** (round 50 measured it: the one it put first had had its count retired in the very same commit, and one of the others had never carried an ordinal at all, while the site that does still say "eighth" went unnamed) — a written-out list beside a property, in the paragraph whose thesis is that a written-out list beside a property is the rot, committed by the round that named the class. Retiring the count and then citing a copy of it is the rot twice over; enumerating where the copies are is the third time, so the sites are deliberately not listed here: grep `office.py` for the ordinal words (`eighth`, `ninth`) if you ever need to find one, and read what turns up as archaeology of when a comment was written, never as a total. What is enforced is `_HOSTILE_SHEETS`/`_HOSTILE_DOCUMENTS` — the enumerated file shapes, one line added per new shape — and the two named invariants over them; nothing here or there is a total, and no reader should go looking for one. Every count read out of a file is bounded at the sheet's real address space: `_CELL_REF_RE` for a cell reference, `_ROW_REF_RE`/`_MAX_ROW_NUMBER` for `<row r>` (a bare `int()` is not a bound — it refuses only above CPython's 4,300-digit limit, and 4,000-digit row numbers turned a 31 KB attachment into a 16 MB response), `_MAX_COLUMNS` for a Word `<w:gridSpan>`. The *number* of `<mergeCell>` elements is one too — `_merge_map()` bounds what each merge costs, but 140,000 of them are 9 KB zipped and were 341 ms and 54 MB of parsed tree before `_collect_merge()` stopped the read at the window budget. And an index the file declares is checked against what it indexes: `strings[-1]` is not an error in Python, it is the LAST shared string, so `<c t="s"><v>-1</v></c>` used to show a value from the other end of the workbook in a cell that holds nothing. A `.docx` renders as a *document*, in the sense Google Docs' **pageless** mode means it: a US-Letter sheet (816px at 96dpi, 96px margins -- literal paper, so the metaphor is the geometry) on a darker desk, a heading scale driven by an `office-h{N}` CLASS rather than by the tag (the tags are shifted down two so the dialog owns `h2`, and a Word `Heading 4` must not render at footnote size because of that shift), real `<ul>` nesting from `<w:numPr><w:ilvl>`, and a server-rendered outline pane. **No page boundary is drawn BY THE SERVER, and an explicit `<w:br w:type="page">` is never one** -- a `.docx` does not record where its pages break, so a boundary claimed as the file's is an invented fact, and one rule in a 40-page document reads as "two pages", which is worse than none. (This sentence read "no page boundary is drawn" full stop until `office_preview.js` started laying pages out in the browser. What the file does not record is where its TEXT falls; the page SETUP it does record, the browser does the layout, and every boundary is captioned "Preview page 3 of 9" in the same phrase as the number. The fragment still ships as one continuous sheet and every paged CSS rule hangs off a class only `paginate()` sets, so with the script dead -- or thrown, and it puts the document back before it re-raises -- this sentence is literally true again.) That is about the BOUNDARY only: the break's other effect, ending the line, is text the file does contain and is kept, because the version that dropped `<w:br w:type="page">` outright rendered Word's own Ctrl+Enter shape (`<w:r>before</w:r><w:r><w:br w:type="page"/></w:r><w:r>after</w:r>`) as `beforeafter` — one word that appears nowhere in the document, which is a worse error than the stray newline it was fixing. What actually fixes the stray newline is `_trim_runs()`: **a paragraph whose text is only whitespace is Word's blank line in every shape a file writes one** — an empty `<w:p>`, a lone `<w:br>`, a run of spaces, an NBSP, a `<w:tab/>` — and is dropped, whatever style it carries, so a page break alone in a paragraph no longer spends one of `_MAX_BLOCKS` and a whitespace-only HEADING no longer puts an `<a href="#office-hN">` with **no accessible name** in the outline pane. `word/numbering.xml` is deliberately NOT opened for the same reason: without it every list is a bullet and nothing claims to be the file's number, whereas an `<ol>` renumbered from 1 prints `1.` where Word prints `5.`. **`<w:sectPr><w:pgSz>`/`<w:pgMar>` ARE read now**, and this line used to say they were not, on the ground that the number could only arrive as a `style=` attribute or a CSS variable built from file content. Half of that argument stands and half was wrong. What stands: a file-derived number must not reach layout, and a `style=` attribute is a genuinely NEW KIND of sink — Jinja's autoescape closes the HTML container completely and provides **zero** defence inside a CSS one, so `816;background:url(https://evil.example/x)` is emitted verbatim and the browser makes the request (measured). What was wrong: there is a third channel. `_page_setup()` bounds every value (`_TWIPS_RE` before `int()`, then the per-value range) and **quantizes**: the dimensions must match one of `_PAPERS` and the margins round to a quarter inch inside 1..8 steps. **The PAIR check comes LAST, on the quantized pixels**, because those are the numbers the stylesheet lays out with — `paper width - 2 x margin >= _MIN_MEASURE_PX`, because that difference is what a paginator DIVIDES by. The paper it bites on is a NARROW one: A5 is 559px wide and 2in margins a side leave 175px, each margin individually legal. It cannot bite on Letter at all (816 - 2 x 192 = 432px is the smallest measure `_MAX_MARGIN_STEPS` allows there), and this line said for one round that it ran before quantization and that `<w:pgMar w:left="6000" w:right="6000"/>` on Letter reached it — that margin is 17 quarter-inches, so `_margin_steps()` rejects it two checks earlier and the difference it would leave is +16px, not negative. What reaches the fragment is `office-pg-a4-land office-pmv-3 office-pmh-3` — one literal from a frozen set plus two integers this server counted — and every pixel value is hand-written in `office.css`. **A class name cannot carry a value**, so the closed set grew by one enumerated shape rather than opening. Rejecting is the only fallback, never clamping (a clamped margin is a third number that is neither the file's nor the preview's), and the fallback is REPORTED, because "the page size is the file's own" is a lie in exactly the case where it silently was not. `w:orient` is not read at all: Word swaps `w:w`/`w:h` itself for landscape, so the dimensions already ARE the orientation and reading `orient` only manufactures a self-contradicting file with no correct resolution. Multiple `<w:sectPr>` are legal and the first LIVE one wins — Word stores every section's setup but the last on that section's last paragraph, so last-wins lets `_MAX_BLOCKS` decide a paper size, and therefore a page count, for the same file. **"Live" is a rule about the OWNER, not about the element**, and this line said "the FIRST one the walk drains" for one round, which is a different and wrong rule: `<w:sectPr>` NESTS. `<w:sectPrChange>` — what Word writes with Track Changes on — legally contains a whole `<w:sectPr>` holding the setup the author REPLACED, and end events arrive innermost-first, so the drained-first one was the REVOKED one (measured: a document whose live setup is A4 landscape with 0.5in margins rendered `office-pg-letter office-pmv-4 office-pmh-4` under a note reading "The page size is the file's own" — wrong paper, wrong measure and so a wrong page count, asserted as the file's). A section may only live as a direct child of `<w:body>` or of a paragraph's own `<w:pPr>`, so `_Sections.offer()` takes the OWNER — the `<w:body>` or the `<w:p>` — and hops down to the section by direct child only (`p -> pPr -> sectPr`), which cannot see a revision copy at all. **This line named the `<w:pPr>` as the owner for one round, which is one level too low and made the claim false**: `<w:pPrChange>` is the same revision record one level up and legally contains a whole `<w:pPr>`, so offering every element whose local name is `pPr` handed the revoked copy over as a legitimate owner and it won anyway. `<w:pPrChange>` is a child of `<w:pPr>` and never of `<w:p>`, so from the paragraph nothing inside it is reachable. The note beside it is an OBSERVATION and not a count, for the same reason: `sections > 1` told every multi-section document that it "changes its page setup part-way through", including the ordinary continuous section break, which copies the page setup verbatim. `_MAX_SECTIONS_COMPARED` is the bound on comparing them, measured on the worst shape that fits under `_MEMBER_BYTE_LIMIT` (28,000 sections in a **16,707-byte** attachment): 261.7 ms bounded against 340.8 ms unbounded, on a 256.1 ms parse. **The cap is tested after every element, not once per chunk**, and that is what makes the consequence above a rule rather than a coincidence: with the test at the end of a 64 KiB chunk, a document that hit `_MAX_BLOCKS` mid-chunk went on draining the rest of it, so two 450-paragraph A4 documents that both truncate to 400 blocks reached different papers — `office-pg-a4 office-pmv-4 office-pmh-4` at 17,225 bytes of `word/document.xml`, `""` at 332,225. A read boundary was deciding a paper size. Three invariants carry the document half, and the third is the one that produces no symptom if you get it wrong: **`_MAX_BLOCKS` counts paragraphs, so `_group_lists()` runs AFTER the cap** -- fold a run of list items into one block first and a 100,000-item list is ONE block, the cap stops binding entirely, and `notes` goes on saying the document was shown whole (the same class as the four above, an eighth time waiting to happen); **the list tree descends at most one level per item**, or a file alternating `ilvl` 0 and 8 opens eight wrappers per item and the element count becomes `2 x depth x items`; and **the outline is a second copy of every heading, bounded in CHARACTERS** (`_MAX_OUTLINE_TEXT`/`_MAX_OUTLINE_ROWS`) because unbounded it doubles the fragment (+358,404 bytes on a 357,841-byte Korean one). All three are guarded by one named invariant with one parametrized test (`test_the_document_the_fragment_emits_is_the_document_the_budget_counted`, with `_HOSTILE_DOCUMENTS` beside it), the same shape as the grid's. **The eighth round then landed anyway, and it is why that invariant now has a clause about COST.** `_outline()` read no number out of the file and spent its budget in the right unit — it just spent it *after* paying: `" ".join("".join(run.text for run in block.runs).split())` materialised every run of a heading and only then kept 80 characters. `_MAX_TEXT` clips each RUN; nothing bounds the NUMBER of runs in one paragraph but `_MEMBER_BYTE_LIMIT`, and 4 MiB of `<w:r><w:t>` is one heading of ~3.8M characters — measured, a **9.8 KB** attachment took `office.preview()` from 0.034 s / 4.8 MB to **0.333 s / 58.1 MB** to emit a row that is byte-identical either way. That last fact is the whole point: **clauses about the fragment cannot see this shape at all**, so clause (6) prices the read and the outline projection in ALLOCATED BYTES (`_DOCUMENT_COST_CEILING`, 1.5× `_MEMBER_BYTE_LIMIT`; `_OUTLINE_COST_CEILING`, 100× the outline's own character bound) — a ceiling and not a stopwatch, so it fails rather than hangs. `_take()` is the fix and it is the shape to copy: **the bound goes in front of the work**, over a lazy generator the caller abandons. `_table_block`'s cell join was the same shape and older (8.50 MB → 4.89 MB on one 9.8 KB fixture), and it is now the second `_take()` call site rather than a ninth point fix. **The ninth round then landed, in the paragraph, and it was not the last either — the Word table's own cell ceiling followed on 2026-08-27**: `_MAX_TABLE_ROWS` caps a table's rows and `_MAX_COLUMNS` caps what ONE `<w:gridSpan>` may claim, but the emitted grid is rows x cells-in-row and only the rows half was ever counted, so 100 rows of 4,000 `<w:tc/>` was 400,000 `<td>` out of a **4,608-byte** attachment with `notes` reporting the document shown whole — the same wrong-unit shape the spreadsheet half spends `grid_cells()` on, and the same ceiling, because a Word table wider than the widest sheet this preview draws is not a table a reader is reading. `_MAX_TEXT` clips a RUN and `_MAX_BLOCKS` counts PARAGRAPHS, so nothing counted the characters a paragraph puts on paper: measured, a **5,914-byte** `.docx` of three paragraphs reaches the template as **1,155,029 characters** and renders as a 411,896px sheet — 478 pages of it — with `notes` reporting the document shown whole because 3 < 400. `_MAX_PARAGRAPH_TEXT` is that bound and it is `_take()`'s shape applied to a loop: the remaining runs are never visited, and the cut is marked with the same ellipsis `_clip()` uses. Its client-side twin is `paginate()`'s page ceiling, because pagination's cost is driven by PAGES and LINES, which no server cap counts. **Images are still counted, not rendered.** Every `.docx`/`.xlsx` in the vault has ZERO members under `word/media/`/`xl/media/`, so the reader difference today is exactly zero — but those five files were written by openpyxl and python-docx, so a fixture having no images is a fact about this vault and not about a reader's `.docx`; `_MAX_COLUMNS`' comment in `office.py` has the `docProps` and the day to re-measure, and every "the vault's largest/deepest/widest ..." ratio in that file is measured against the same five. What holds the decision up is not that count but the price of the two alternatives: a new route streaming attacker bytes with a `Content-Type` (which would end this feature's "no attachment byte leaves Python as anything but an autoescaped `str`" sentence), or a `data:` URI (base64 x1.33, no gzip middleware, ~5.5 MB of fragment for one member-cap image). SVG is script-capable and no `Content-Type` makes it safe. |
| `moziwiki/templating.py` | Jinja2 environment: autoescape on, `StrictUndefined`, the `urlpath`/`format_date` filters, and `json_for_script`. **Every `Markup(...)` call outside the plugins lives here**, and each carries a `# noqa: S704` explaining itself — `Markup` is the one way a string reaches a template unescaped, so each one is XSS argued away rather than prevented. Enforced by `test_every_markup_call_is_a_declared_trust_boundary`, not by counting: this line used to say "the only four" and there were six, because the number rots every time a static asset is added while the property does not. The templates carry the other half of the same boundary — Jinja's `\|safe` is `Markup` under another name, and `view_page.html` uses it twice (`content_html`, each TOC `item.text`), each argued in the comment directly above it. That guard walks `moziwiki/**/*.py` for `Markup(` and so sees neither of the other two halves; both now have guards of their own. `test_every_safe_filter_in_a_template_is_argued_for` (round 47) requires a `{# ... #}` comment naming any new `{{ x\|safe }}` — this line used to say a third one could only be argued in review, which stopped being true then. `test_every_html_sink_in_the_page_scripts_is_declared` (2026-08-26) is the JS half: an HTML sink in `templates/js/*.js` is the same boundary again, and there is exactly one, an `innerHTML =` in `office_preview.js` assigned this server's own autoescaped fragment. This line described the guard as pinning `innerHTML =` because that is all its pattern could see: it named four sinks in one alternation and required a following `=` for all of them, so `el.innerHTML += x`, `el["innerHTML"] = x`, `el.insertAdjacentHTML(...)` and `document.writeln(...)` each passed in silence — and each escaped the `// XSS`-comment requirement too, since that check only fires for a file already found. **Every SPELLING of a sink, not one spelling of every sink**: `_HTML_SINKS` now matches all of those plus `outerHTML`/`srcdoc`/`document.write`, and `test_the_html_sink_pattern_sees_every_spelling_it_names` is the table that fails when it stops seeing one, because a regex matching nothing passes `found == declared` in silence. (The `\|` escapes are this table's own gotcha below — an unescaped pipe in a cell kills the whole table.) |
| `moziwiki/templates/_macros.html` | `office_cells` (Word tables) and `office_grid` (spreadsheets) are deliberately **two macros**, not one: a Word table has no column letters, no sheet row numbers and wants its text to wrap rather than be clipped to a uniform column width. `office_cells` is shared by `office_document`'s `table` block and must stay as it is. `office_notes` takes the whole `Preview` and not a list, because the caveats come in **five groups** and only one of them is true in every state: `notes` always, `flat_notes`/`paged_notes` swapped by `office_preview.js` when it actually lays pages out (the un-scripted state ships COMPLETE and visible, the scripted one `hidden`), and `paper_notes`/`squeezed_notes` swapped by a MEDIA QUERY in `office.css` at the breakpoint that squeezes the paper -- by CSS and not by script, because a reader whose script never ran is in one of those two states just the same, and "The page size is the file's own" is measurably false in the squeezed one. `office_list` is the recursive macro in this file, and the reason is: a real `<ul>`/`<li>` tree means the template opens and closes literal tags, so no element name is ever assembled as a string in Python. **The set of attributes built from file content is no longer "the two integer spans"** — `office_document` adds a heading level 1..6 as a class suffix, a server-minted block counter as an `id`/`href` suffix, and (2026-08-27) the paper's class list, `office-pg-{paper} office-pmv-{N} office-pmh-{N}`, where the paper name is a literal from `office._PAPERS` and the two margin steps are integers 1..8. The PROPERTY is unchanged (every one of them is an integer this server counted; not one character is copied out of the file), but the SET grew, and `office_preview.html`'s header comment — which named only `colspan`/`rowspan` — was corrected in the same commit to name all four and to say why the authority moved out of prose: `tests/test_office_preview.py`'s `_DOCUMENT_ATTRIBUTE_SHAPES` is the enumerated, enforced copy and is the one that cannot rot; `office_grid`'s comment now scopes its own "no attribute derived from the file" claim to itself instead of cross-referencing that header. |
| `moziwiki/templates/` | Jinja2 templates: `base.html` (shell, whose block names themes rely on: `docs/SPEC.md` §4.18), `_macros.html` (shared fragments), one per screen, plus `office.css` and `js/*.js` inlined verbatim. `wiki.css` is NOT here any more — it moved to `moziwiki/static/wiki.css` on 2026-09-01 and `base.html` LINKS it. **`office.css` is now the one stylesheet this app still inlines**, and the gate's argument had to be restated when the comparison it rested on ('`base.html` inlines `wiki.css` into every page anyway') stopped existing. The argument that remains is its own and is enough: **a page emits only what it uses**, and the Office chip and its dialog only exist on a page carrying an `![[report.xlsx]]` embed, so it sits in the head of `view_page.html` on the same `needs_office` condition as `OFFICE_PREVIEW_JS` — in the head, because a theme's stylesheet has to come after it. Whether this sheet should be linked too is an OPEN follow-up — the trade runs the other way there (one more request for bytes those pages genuinely need). `wiki.css`'s own comment had said for one round that the next few-kilobyte addition should buy that gate rather than extend the global sheet; the pageless-document rendering was that addition. `office.css` also owns **the one surface in this app that does not follow `prefers-color-scheme`**: the document surface — the Word paper, the paged sheets, a Word table, and the spreadsheet's cells, column-letter header row and row-number gutter — is **light in both themes**, and the desk, the dialog, its header, the Download button, the sheet tabs, the outline pane, the formula readout and the notes all still flip. That is a reversal, and the argument is the feature's own: this preview renders NONE of the file's own colours, so every background on screen is a substitution, and a `.docx` page is white — substituting dark is a bigger departure from the file than substituting white. `--paper` alone is not the change (dark mode's `--ink` is #EDEDED, which on white paper is 1.17:1), so the surface has its own token set, `--paper`/`--paper-raised`/`--paper-ink`/`--paper-ink-dim`/`--paper-rule`/`--paper-accent`, and two of those are deliberately not the obvious light token: `--paper-ink-dim` is `--diff-hunk-text`'s #5B6472 because the gutter's column letters are TEXT on `--paper-raised` where `--ink-dim` is 4.434:1, and `--paper-accent` aliases `--accent-solid` because `--accent`'s dark value is 3.64:1 on white. `office.css` is also where **every page-geometry number lives**, hand-written, one rule per paper and per quarter-inch margin step — `office.py` picks a class name out of a frozen set and never a value, and `test_the_paper_classes_office_py_can_emit_all_have_a_rule_in_office_css` fails if the two sets drift. Measured when it moved: a page with no attachment went 68,012 -> 52,978 bytes. **Both numbers are the chip-and-dialog era and all of it has since rotted three ways** (the third: since `wiki.css` was un-inlined the 52,978-byte baseline no longer exists at all — that same page is 22,941 bytes now) — re-measured on the same page pair the suite builds (2026-08-27), the un-gated page is 953 bytes off that figure and the saving is many times what it was, because `office.css` and `office_preview.js` have each more than doubled. The current bytes are deliberately NOT copied here: `view_page.html`'s `needs_office` comment says out loud that it is the one place the size is written down, having just watched the same number rot in `views.py` — a number kept in two files is re-measured in one. Because it moved, `office.css` now **restates** the global rules the fragment depends on instead of inheriting them: `table.office-table { display: table }` against `wiki.css`'s `table { display: block }`, and `.office-page { overflow-wrap: anywhere }`, which had been arriving from `wiki.css`'s `article` rule only because the macro happened to pick the `article` tag. Views pass **data**, never HTML — if you find yourself building a tag in Python, it belongs in a template or a macro. |
| `moziwiki/static/` | Served by `app.mount("/static", StaticFiles(directory=templating.STATIC_DIR))` — `main.py` mounts the constant, never a second spelling of the path, because two spellings that drift do not raise, they render every page UNSTYLED. Holds `vendor/` (cytoscape, mermaid; KaTeX is CDN) and, since 2026-09-01, the first-party `wiki.css`. **The mount deliberately sets no `Cache-Control`**: the vendor URLs are hard-coded and not content-addressed, so a blanket `max-age` would trap a vendor bump in every warm cache with no way to bust it. `wiki.css` gets per-asset freshness from `?v=<content hash>` in its own URL instead. |
| `moziwiki/storage/base.py` | `WikiStorage` abstract interface. |
| `moziwiki/storage/local.py` | The only implementation, and the **only place this codebase imports SimpleRCS** (`from simple_rcs.simple_rcs import SimpleRCS`). |
| `moziwiki/routers/pages.py` | JSON CRUD API (`/pages`). |
| `moziwiki/routers/wiki.py` | Wiki-wide JSON (`/recent-changes`, `/graph`, `/search`, `/sections`, `/check-links`, `/preview`, `/orphan-assets`, `/ambiguous-targets`, `/external-changes`, `/reconcile`). `/preview` and `/check-links` are the browser editor's pair -- both take unsaved markdown in the body, one says what it will LOOK like and the other what it will LINK to. `/preview` renders through the identical `render_page_html()` call `view_page` uses, off the same `render_inputs` helpers and the same `MAX_EMBED_EXPANSIONS` budget: a preview that can succeed on a document the page view then refuses is the one failure the endpoint exists to rule out, and `test_the_page_view_bounds_transclusion_fan_out` pins that they read one name. |
| `moziwiki/routers/assets.py` | Serves attachments (`GET /assets/*`) and previews the two Office kinds (`GET /assets/*/preview`, an HTML **fragment** for the dialog in `view_page.html`; the suffix route is registered before the greedy one). Its extension allowlist IS `markup.EMBEDDABLE_EXTENSIONS`, not a second copy — a file this app cannot display has no reason to be downloadable from an *embed* route either (`docs/SPEC.md` §4.10 D5). `.xlsx`/`.docx` joined that set on 2026-08-26 without splitting it, because the test was always "can this app show it" and `office.py` made the answer yes — D5's amendment is the argument, including why `SERVABLE_EXTENSIONS` is still unbuilt. Those two, and **only** those two, are served with `Content-Disposition: attachment`: that header is what tells a browser not to render a response where it was requested, so putting it on the other four kinds would blank every image embed in the wiki. **`POST /assets` uploads** (2026-08-31), which reverses SPEC §4.10 D11 -- see `Settings.allow_upload` for the argument, and note the two properties that make it defensible: the extension allowlist IS the serving allowlist (`EMBEDDABLE_EXTENSIONS`, so an upload can never be a permanent 404), and `store_asset()` NEVER overwrites (attachments have no history under D10, so a collision becomes `report-1.xlsx`). `WIKI_ALLOW_UPLOAD=false` removes the route and the editor's affordance together. |
| `moziwiki/routers/views.py` | Server-rendered HTML (`/wiki/*`), plus `/` itself — a **307** to `/wiki`, never a 308 (a permanent redirect is cached indefinitely and would freeze the un-taken "configurable start page" decision). Everything outside this file's path prefixes stays **JSON, deliberately**: no catch-all `/{path:path}` (it turns `POST /typo` into `405 Allow: GET` — a manufactured `Allow` for a path nothing answers, exactly what round 42 stopped) and no `Accept` negotiation (it would drag `assets.py`'s dead-attachment 404s into HTML). Read `site_root`'s docstring before changing any of that. Route registration order matters — see its module docstring (suffix routes before the greedy bare route). |
| `moziwiki/mcp_server.py` | MCP surface for AI agents, mounted at `/mcp` **only** when `WIKI_MCP_TOKEN` is set. A **thin adapter** — every tool delegates to a `WikiStorage` method. Its writing conventions (`INSTRUCTIONS`) are the deployed copy of this wiki's markup rules; keep them in sync with `docs/SPEC.md` §5.3.2. The mount itself lives in `main.mount_mcp` so the end-to-end tests drive the real wiring, not a copy of it. |
| `docs/SPEC.md` | Design rationale — why no persisted index for backlinks/recent-changes/graph, tier breakdown for Obsidian markdown features, non-functional requirements. |

## Conventions

- **No persisted index, ever, without a real justification.** Backlinks,
  recent-changes, and the link graph are all computed on the fly by scanning
  every page per request (see `docs/SPEC.md` §4). This is a deliberate
  YAGNI-until-it-hurts choice for this scale — don't "fix" it by adding a
  cache/index without discussing the tradeoff first.
- **History lives in SimpleRCS files, in git or in RCS files, never anywhere else.**
  `WIKI_ENGINE` picks one per vault (`storage/local.py`, `storage/git.py`, `storage/rcs.py`).
  Don't add another log format (DB table, jsonl, etc.) for anything
  history-shaped. A change to what `WikiStorage` promises has to hold in all of them.
- **`simple-rcs` has a floor (0.2.7), not a pin.** Earlier releases return the
  wrong text for older versions without raising. `tests/test_simple_rcs.py`
  asserts what this app needs from it, against the raw dependency. The guards in
  `storage/local.py` stay: they protect histories an older build already
  damaged. `docs/SPEC.md` §10 has the measurements.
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
- **An unescaped `|` inside a GFM table cell starts a new cell.** The table
  survives (`render._patch_table_rows()` pads a short row and folds surplus
  cells into the last one; mistune alone drops the whole table), but the text
  after the pipe lands in the wrong column. A wikilink's display pipe takes
  the ordinary escape like any other content pipe: `[[page\|display]]`,
  `[[page#Heading\|display]]`, `[[page#^blk\|display]]` and
  `![[file.png\|label]]` all keep the table and address exactly what they
  say. `markup.link_parts()` is the one body that removes that backslash, for
  both the renderer and the extractors, so `/graph`, `check_links`, backlinks
  and the red-link styling all see the target the author wrote. This line
  named `#Heading` as THE spelling for one round, which was an artefact of
  the bug — the heading was simply the one group whose stray backslash
  `slugify_heading()` threw away. Two things still put a live pipe in the
  row: `\\|` (an escaped BACKSLASH, then a real pipe) and `\ |` (a space
  between the two, so the backslash escapes nothing) — mistune's
  `_is_escaped_pipe()` counts the whole RUN of backslashes abutting the `|`
  and escapes on an ODD count, which is the rule behind both. **The escape is
  removed from the target and the heading, and NOT from the alias text**:
  `[[page\|a\|b]]` keeps the table and the right page but shows the reader
  `a\|b`, and `![[file.png\|a\|b]]` puts the backslash in the alt text
  (measured; it reads the same in a paragraph, so it is not a table wart).
  There is no spelling of a bare `|` inside an alias in a table — put the
  pipe outside the link. One consequence of "exactly one backslash comes
  off" is worth knowing before touching `link_parts()`: a target that
  really ends in an odd number of backslashes can never sit in front of an
  ESCAPED pipe, so `move_page(..., rewrite_links=True)` onto such a name
  writes `[[New\\|shown]]` — the right page behind a live pipe — rather than
  the `[[New\|shown]]` that names a different page.
  It is not wikilink-specific — any content pipe does it.
- XSS: any value embedded in an inline `<script>` block must go through
  `templating.json_for_script()`, not `json.dumps()` alone — a raw `</script>`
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
  Measured in round 56: the render forces that thunk **0 times** on the largest,
  median and empty pages, while the `get_backlinks()` call that used to sit two
  lines below it forced it on 18 of 20 pages — a scan of 112 other pages'
  links makes "some link fails to resolve by filename" near-certain, so the
  thunk was doing its job and the line under it was undoing it. The backlinks
  panel is now computed only when a reader opens it (`?backlinks`, docs/SPEC.md
  §4.1); do not put an unconditional wiki-wide call back on this route.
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
- **`delete_page()` has TWO success shapes, and the second one touches no
  file.** The ordinary one unlinks a live page and tombstones its history.
  The second takes a path with a history and NO live file — history someone
  orphaned by deleting or renaming the file in Obsidian, which is exactly
  what `GET /external-changes` reports — and records the tombstone alone.
  Before round 56 that path was a `PageNotFoundError`, so the report named a
  fix for precisely the paths on which the fix 404'd. Three things follow.
  (1) `capture` is `None` on that path, so any new branch that dereferences
  `capture.witness` has to sit BELOW the `if not page_exists_live: return`,
  and any branch that must run before the tombstone has to sit ABOVE it.
  That `return` is load-bearing and measured: without it, clearing the
  report for the last page in a folder deletes the FOLDER, and a path now
  occupied by a DIRECTORY trips `_refuse_if_hard_linked` (every directory
  has `st_nlink >= 2`) into a 500 about hard links, after the tombstone is
  already durable. The `capture = None` half of the pair is a statement
  rather than a guard — `_capture_out_of_band_content()` already answers
  `("clean", _NO_LIVE_FILE)` for a missing file, so making it
  unconditional changes nothing (measured). (2) The gate is
  `_is_tombstone_log()`, the same predicate `external_changes()` uses in its
  own pass 2; narrowing it to a bare `== "[deleted]"` looks like a
  tightening and lets a DELETE stamp a second tombstone over a
  `[moved to X]`, destroying the only record of where the page went, with no
  undo in SimpleRCS. Two copies of that rule drift into a report that lists
  a path the delete refuses. (3) Over HTTP the shape is a BARE `DELETE`:
  every `If-Match` fails including `"*"` (RFC 7232 §3.1 — there is no live
  representation for one to match), the 412 body echoes the same version in
  `expected` and `current` and that is correct rather than a bug, and 428
  does not fire because a delete that discards nothing unread is not asked
  for a precondition it could not satisfy. The `renamed` verdict has no
  such call: rename the file back OUTSIDE the wiki first, then
  `move_page()`. `docs/SPEC.md` §9.8 has both procedures and their cost.
- **Never build `mcp.streamable_http_app()` without passing
  `transport_security`.** Left to its default (`host="127.0.0.1"`) the SDK
  auto-enables DNS-rebinding protection scoped to localhost, and every
  request to a wiki served on a real hostname is answered **421**. A smoke
  test against 127.0.0.1 cannot see this — `main.mount_mcp` always passes
  explicit settings, and `tests/test_mcp_server.py` pins the hostname case.
- **Cross-site writes are refused by app-wide middleware, not by a route
  dependency.** `CrossSiteWriteGuard` (`routing.py`) rejects any unsafe
  method whose `Sec-Fetch-Site` the browser reports as anything other than
  `same-origin`/`none` — above the router, with **nothing to configure**.
  Two properties are load-bearing. A new write route is covered the day it
  is written rather than the day someone remembers a dependency, and
  `POST /assets` is itself the argument: it arrived as a CORS-simple
  `multipart` upload and answered **201** to `https://evil.example` with the
  file in the vault (`POST /reconcile`, body-less, answered **200** and
  committed an `(external edit)` version). And the refusal lands before body
  parsing, so a rejected upload writes no bytes and a rejected sweep commits
  nothing. Do not replace this with an `Origin` allowlist or a setting:
  behind a TLS-terminating proxy the app does not know its own origin, so
  such a check could only ship defaulted off — round 47's `allowed_origins`
  finding is the same mistake in the other direction. A request carrying no
  `Sec-Fetch-*` at all passes, deliberately — that is curl, the importer and
  MCP, and a page cannot suppress the header. `tests/test_routing.py`
  enumerates the writes from `app.openapi()` and drives the REAL app through
  conftest's `client` fixture; wrapping a throwaway app in the middleware by
  hand stays green with `main.py`'s `add_middleware` line deleted (measured),
  the fixture version goes red.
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
  The fence scanner takes the same side and had to be made to: an unclosed
  fence used to run to end of document, which is only correct when the
  opener really was top level — a premise `mask_fenced_blocks()` cannot
  check and has been measured getting wrong once per audit — so it now
  restores the body and keeps only the delimiter runs blanked, and a
  `[[link]]` an author wrote inside one is rewritten by
  `move_page(rewrite_links=True)`. That is the trade written down in SPEC
  §5.3.4, not an oversight; do not "restore CommonMark" here.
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
- **An inherited colour loses to any bare element rule in `wiki.css`**, and
  `office.css` is a second stylesheet rendering inside it. Specificity never
  enters into it: a value an element INHERITS is beaten by any rule that
  matches that element directly, so `.office-page { color: var(--paper-ink) }`
  does nothing for a tag `wiki.css` colours by name. The Office preview's
  document surface is deliberately **light in both themes** (the paper, the
  paged sheets, the grid's cells and gutters, and every ink/rule/accent on
  them — the desk and all the dialog chrome still follow
  `prefers-color-scheme`), and the heading tags are shifted down two, so a Word
  `Heading 1` is an `<h3>` and matched `h1, h2, h3 { color: var(--ink) }`:
  #EDEDED on white paper, **1.17:1**, a heading that is simply not there. It
  shipped, and a screenshot caught it rather than any contrast number the
  stylesheet states. Same family as `table { display: block }` and `[hidden]`
  below — where a global rule is load-bearing for this fragment, `office.css`
  restates it. `test_no_global_rule_colours_anything_on_the_light_locked_surface`
  enumerates the intersection and fails when either set grows — **the
  enumeration is `_GLOBAL_RULES_THAT_REACH_THE_PAPER` and not this sentence**,
  which named `h3` and `th` for one round while the set had three keys. The
  third is `td`, and it is the one that matters here: it is in the set because
  `th, td { border: 1px solid var(--rule) }` reaches every cell of both tables
  on the paper, and the earlier `(color|background)` scan the test's own
  comment records "never put `td` in the set at all". Same rot as the `Markup(`
  count and the `markup.py` constant list above — a written-out list beside a
  property that does not need one;
  `test_the_document_surface_is_light_in_both_themes_and_its_frame_is_not`
  enumerates both halves of the light/themed split. The contrast numbers are in
  `office.css`'s own THE DOCUMENT SURFACE block and are guarded by
  `test_the_office_papers_light_locked_tokens_clear_wcag_contrast` — the first
  guard in `tests/test_wiki_views.py`'s contrast family that reads
  `office.css` at all; every other one reads `templating._CSS`, which is
  `wiki.css` (now `moziwiki/static/wiki.css`) and cannot see this file.
  Since 2026-09-01 `_CSS` is no longer the value that ships: it is (a) the
  source of the `?v=` fingerprint in `CSS_URL` and (b) the string those ~8
  guards read. The ONLY thread tying it to what a browser actually receives
  is `test_the_stylesheet_the_page_links_is_the_stylesheet_this_process_read`,
  which GETs the linked href and byte-compares — **do not weaken it to a
  "a `<link>` exists" check**; the whole contrast family hangs off it.
- **Jinja's autoescape gives you nothing inside a `style=` attribute.** It
  closes the HTML container completely — `816" onload="alert(1)` cannot leave
  the attribute and `816></article><script>` cannot open a tag — and then
  `816;background:url(https://evil.example/x)` is emitted **verbatim**, the
  declaration parses, and the browser makes the request (reproduced through
  the real `templating.env` and Chromium, `ERR_NAME_NOT_RESOLVED` in the
  console for the attacker's host). This is the CSS analogue of the
  `json_for_script` gotcha above. A file-derived value in a `style=` attribute
  is therefore guarded by a Python bound with **nothing under it**, which is
  why `office.py`'s page geometry arrives as a class name from a frozen set
  instead: a class name cannot carry a value at all. A `<style>` ELEMENT is
  strictly worse — it is a raw-text element, so escaping `<` does nothing and
  `</style>` ends it.
- **An HTTP header value is a ByteString, so `fetch` refuses a non-Latin-1 name
  before the request leaves the browser.** Measured:
  `new Headers({'X-Wiki-Author': '홍길동'})` throws
  `TypeError: Failed to construct 'Headers': String contains non ISO-8859-1
  code point` — not a server-side 4xx, not a mojibake'd commit, nothing on the
  wire at all. On this deployment that is the ordinary case rather than an edge
  one, so `templates/js/edit_save.js`'s `authorHeaderValue()` sends the name's
  UTF-8 BYTES one per code unit — byte-identical to what `curl -H` sends, which
  is why `dependencies._fix_latin1_mojibake()` recovers it with no server
  change. **Do not "simplify" that into a plain assignment**: it looks
  identical for an ASCII name and breaks saving outright for every other one,
  and the names it breaks first are this team's.
  `test_wiki_editor_sends_the_author_it_shows_and_nothing_else` fails if the
  encoding step is removed.
- **A modal `<dialog>` IS painted onto every printed page — and this entry
  said the exact opposite until 2026-08-28.** What it said was a real
  measurement, not a guess: Chromium did not fragment top-layer content into
  the print flow, so `page.pdf()` returned the same pages of the document
  underneath whether the dialog was open or closed, every `@media print` rule
  inside it computing exactly as written, and print CSS for anything inside a
  modal was therefore unreachable rules. **That did not survive a Chromium
  release.** Re-measured on 151.0.7922.34: with the dialog open, its content is
  printed *over* the article — on a minimal repro, on every one of the four
  pages, plus its button where the geometry puts one. The article prints
  identically either way, so this is an overprint, not a replacement, and which
  chrome lands on which page is a function of the dialog's own layout — which
  is why the numbers for the real preview live in one place and not here. The
  fix is one print-media rule setting `display: none` on the dialog, **and it
  landed on 2026-08-28**; it needs **both** halves or it silently does
  nothing: it must
  carry `[open]` to tie on specificity with the `display: flex` rule that opens
  the dialog, and it must come after it to win by order (measured both ways —
  without `[open]` the dialog computes `display: flex` in print media and still
  prints). `office.css`'s PRINT block is the single site for the numbers — for
  the overprint, for the article the rule gives back, and for the measured
  reason the rule HIDES the dialog rather than printing the preview (hiding
  everything but the dialog prints one page holding 8 of a 120-paragraph
  document, so print support for the preview is still the `beforeprint`
  relocation and not CSS); this entry deliberately keeps none of its own.
  **Re-measure before trusting any print claim, this one included** — the last
  one was reproducible right up until it wasn't.
- **`max-width` on paper makes pagination a function of the window.**
  `.office-page` used to be `max-width: 51rem`, so the measure shrank with the
  dialog: the same document paginated to 85, 96 and 281 pages at panel widths
  of 1400, 1000 and 700px, and a "page" holding 154px of text is not a page.
  The paged sheet is a fixed `width` and `paginate()` REFUSES outright unless
  the continuous sheet it measured is exactly the width of the paper it was
  about to lay out on — measuring at one width and laying out at another put
  four of seven pages over their own paper by up to 133px. BOTH sheets
  are a fixed `width` and the DESK is what scrolls. The continuous one was a
  `max-width` for one round, and that had two consequences worth knowing. It
  made pagination NON-MONOTONIC in window width — measured on the vault
  report, 620–920px continuous, 940–980px paged, 1000–1160px continuous again,
  so widening the window from 980 to 1000 LOST the pages — and this line said
  "below roughly a 1,170px viewport a Letter document is shown as one
  continuous sheet", which was wrong across the whole 940–990 band. The real
  cause was `.office-page > * { max-width: 100% }`, written for the continuous
  sheet's blocks: it also matched the `.office-sheet` **`paperBox()` measures
  the paper with**, so the paginator compared the article against a paper that
  did not exist — and in the paged state it matched every sheet and beat its
  own `width: var(--page-w)` from the cascade, re-flowing the paper to 594px
  at a 700px dialog and running five sheets past their own bottom edge by up
  to 246px. That rule is now scoped by STATE (`:not(.office-paged)`) and by
  ELEMENT (`:not(.office-sheet)`), and a test fails if a `max-width` reaches a
  `.office-page` child without saying which state it is for. Wide paper still
  wants a wide dialog (`office.css` widens `dialog.office-preview-dialog` for
  **the papers WIDER than portrait Letter**, which is four of them), but this
  line said "the four landscape papers" for one round and both halves of that
  were wrong: `_PAPERS` holds FIVE landscape entries, and the fifth,
  `a5-land`, is 49.625rem against portrait Letter's 51rem, so `office.css`
  leaves it out for fitting already. Width is what decides membership, not
  orientation — a wide PORTRAIT paper would need the rule too. A narrow dialog
  now scrolls the desk instead of
  losing its pages. The paper IS still squeezed at the phone breakpoint, and
  there the fragment swaps in a different note by MEDIA QUERY — "the page size
  is the file's own" is false in that state, and which sentence a reader gets
  must not depend on a script having run.
- **`slugify_heading()` is shared by heading ids and `[[Page#Heading]]`
  targets on purpose** — change one behaviour and you change both, which is
  the point. It reduces a wikilink to its visible text first; without that,
  `### [[#D1. Title|D1]]. Title` (this wiki's own house style) produced
  `d1-titled1-title` while links to it slugified to `d1-title`, silently
  killing every such anchor across ~110 imported pages.
- **Any line ending in `"ver "`/`"version "` is refused with a 422 before the
  commit — not just `"ver @"`/`"version @"`.** SimpleRCS finds a block header
  with an UNANCHORED `rfind`, and the block frame `key @value@;` supplies the
  `@` from its own closing delimiter, so the author's text needs no `@` at all
  to become a marker. And the line need not be the document's last: a reverse
  delta emits the old lines `rstrip("\n")`-ed and joins them, so ANY line can
  become a later commit's terminal delta line. That is why the predicate is
  PER-LINE. There is one predicate, `_cannot_be_stored_in_srcs()`, and it runs
  against the STORED form (`_for_simple_rcs()`) — run it against raw input and
  it misses CRLF pages. `_SRCS_HEAD_MARKERS` is the single place to change if
  simple_rcs ever changes the header string. `move_page()` also checks the
  DESTINATION PATH, because the tombstone log is `[moved to {dest}]` and lands
  in the OLD page's history — measured, that call returned a successful
  MoveResult while permanently bricking the old name. **The capture site
  (`_capture_out_of_band_content()`) deliberately keeps its 500**: what it
  commits is someone else's text found on disk, not the caller's, so "rephrase
  and save again" would be a lie. See docs/SPEC.md §4.11 for the measurements
  and the remaining gaps. **This check cannot see a `.srcs` an older build
  already broke** (deliberate — checking the head would lock pages with no way
  to fix them): recovery is out-of-band, delete `.srcs/<page>.md.srcs` and the
  next write re-seeds it as an `[external edit]` v1.0.
- **`caplog` proves nothing about the deployed process.** It attaches its own
  handler to the root logger, so a `caplog` assertion says a record was
  *emitted* — never that anything running under `uvicorn moziwiki.main:app`
  would ever see it. Round 56 found ~97 log assertions in this suite that
  stayed green either way while the app's own INFO lines reached stderr zero
  times in a real process, including the one SPEC §4.5's fifth residual names
  as its ONLY mitigation. The only thing that can tell the two apart is a
  subprocess running under the real `uvicorn.config.LOGGING_CONFIG` — see
  `test_a_capture_log_record_reaches_a_handler_in_the_deployed_process` in
  `tests/test_main.py`, which asserts the logger NAME and level in the child's
  stderr rather than merely that something printed.
- **`_configure_logging()` must run before `mount_mcp()`, at import time.**
  `logging.basicConfig` no-ops the instant the root logger has a handler, and
  `mount_mcp()` imports `moziwiki.mcp_server`, whose module-scope
  `MCPServer(...)` calls the MCP SDK's `configure_logging()` — which calls
  `basicConfig` as a side effect, with its own `%(message)s` format. Measured:
  move the call below `mount_mcp()` and the guard above goes red on `mcp-on`
  only (the records still appear, with no level and no logger name, under the
  SDK's format), while `mcp-off` still passes — which is exactly why the guard
  is parametrized over both and matches on the name. A lifespan/startup hook
  is two steps too late: the import has already happened.
- **The writing constraint that came with an inlined sheet moved with it.**
  `wiki.css` used to be inlined into every response, so writing a tag name
  literally in one of its comments made that name a substring of every page and
  a plain `assert "<pre" in resp.text` a false positive. Since 2026-09-01 that
  is **no longer true of `wiki.css`** — it is linked. It IS still true of
  `office.css` and of everything under `templates/js/`, which are still inlined
  verbatim; both files carry the constraint in their own headers now. The
  original comment in `static/wiki.css` was rewritten to say it no longer binds
  rather than deleted — unwinding prose that is now merely inert buys nothing
  and can lose something.
- **A 404 on `/static/wiki.css` renders UNSTYLED rather than raising**, which
  is the failure mode nobody notices in a test. Two defences, and the first is
  the load-bearing one: `templating.py` reads that file at IMPORT time, so a
  missing sheet is a hard crash at process start — mounting a directory alone
  cannot produce that failure. Second, `main.py` mounts `templating.STATIC_DIR`
  rather than re-spelling the path, so there is one spelling to be wrong. The
  guard actually GETs the href the page links and byte-compares it against
  `templating._CSS`.
