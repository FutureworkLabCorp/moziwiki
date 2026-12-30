"""Reads `.xlsx` / `.docx` attachments into plain data for a template to render.

**Data, never HTML.** Every function here returns dataclasses of `str`/`int`/
`bool`; the tags are built by `_macros.html`'s `office_sheets`/`office_document`
macros, which
means Jinja's autoescaping is what stands between a hostile cell and the
reader -- exactly the arrangement AGENTS.md asks for ("Views pass data, never
HTML -- if you find yourself building a tag in Python, it belongs in a template
or a macro"). A cell whose literal text is `<script>alert(1)</script>` is a
`str` here and `&lt;script&gt;...` there, and **this feature adds no new
unescaped-HTML boundary at all** -- no `Markup` wrapper in Python, no `safe`
filter in a template. That is the whole reason this module hand-reads OOXML
instead of taking a converter dependency: the two
obvious libraries (`mammoth` for Word, and any HTML-emitting spreadsheet
converter) return an HTML *string*, which would have had to reach a template
unescaped -- the codebase's first such string derived from an
attacker-controllable binary.

**Stdlib only.** `zipfile` + `xml.etree.ElementTree`; an OOXML file is a zip of
XML parts and the subset a preview needs (cell values, shared strings, merges,
paragraph runs, table cells) is small enough to read directly. Measured
alternatives, for whoever revisits this: `openpyxl` + `et_xmlfile` is 883,202
bytes for the spreadsheet half alone and returns a data model this module would
then still have to walk; `mammoth` + `cobble` is 159,688 more and returns HTML
that needs a sanitizer (`nh3`, 3,990,710 bytes of compiled Rust -- and a build
step, which this project does not have) to be safe at all. None of that buys a
feature this file does not deliver, and all of it lands on the "new Python
dependencies need a real reason" side of the ledger.

**What a preview is not.** It is a readable approximation, and the gaps are
*said out loud* in `Preview.notes` rather than left for a reader to discover by
comparing against Excel -- the same policy `wiki.css`'s `.wiki-embed-missing`
comment already states for missing embeds ("a silently empty gap is
indistinguishable from content that simply isn't there"). Colours, fonts,
borders, column widths, currency/accounting formats and embedded images are all
dropped; dates, times and percentages ARE converted, because a raw serial
(`46260` for a date) is not an approximation of anything a reader can use.

**Hostile input is the design constraint, not an afterthought.** This runs in
the one process that serves the whole wiki (AGENTS.md: "One worker, one
process, per `WIKI_ROOT`"), on a GET with no authentication, over a file that
arrived by Dropbox/Obsidian/Finder without passing through this app. Three
guards, each with a test:

1. **No MEMBER is ever `read()` whole, and no member is ever *expanded* whole
   either.** `_read_capped()` decompresses at most `_INDEX_BYTE_LIMIT` bytes
   of a workbook index part (the only parts it is asked for, and the ones no
   display budget reaches), every streaming reader stops at
   `_MEMBER_BYTE_LIMIT` -- `_INDEX_BYTE_LIMIT` for `xl/sharedStrings.xml`,
   which streams rather than being read whole -- and the sheet/document
   walkers stop *feeding* the parser once their row/block/table caps are met
   -- so a 30,000-row export costs the first 200 rows, not all of it. Bytes
   read are not the tree they become, which is the half this paragraph rested
   on the display caps for: those all count an element KIND (a `<row>`, a
   `<w:p>`, a `<w:tc>`), so a part built out of anything else met no cap at
   all -- a worksheet of 419,430 junk elements held 138 MB out of 9,109 bytes.
   `_MAX_LIVE_ELEMENTS`, `_MAX_DOCUMENT_ELEMENTS` and `_MAX_ELEMENT_DEPTH` are
   the same rule stated in the unit the parser produces. Measured on a zip bomb (2,094,003 bytes on disk
   declaring 2,147,503,226 uncompressed): `openpyxl` returns after 23.6 s and
   2.36 GB of RSS; this module answers in milliseconds because it stops
   reading. Bytes are only half of it: a cap on what is READ does not bound
   work driven by what a part *declares*, which is how a 1,029-byte workbook
   holding one `<mergeCell ref="A1:XFD1048576"/>` used to drive this process
   past 2.4 GB of RSS and run for minutes (measured on this branch, before
   `_merge_map()` was bounded by the display window instead of by the
   declared range). **This paragraph said "nothing", not "no member", for
   several rounds, and the container's own index is the exception**:
   `zipfile.ZipFile(path)` reads the whole central directory into one bytes
   object and expands it into one `ZipInfo` per record before any limit in
   this module exists, and nothing here bounds the record count. That is an
   ACCEPTED risk rather than an unnoticed one, because it is the one shape in
   this file whose cost is linear in the attachment rather than exploding out
   of it: measured on this machine, a `.docx` whose central directory holds
   nothing but empty-named records costs 0.049 s / +7.7 MB RSS at 20,002
   records (0.94 MB on disk), 0.247 s / +32.1 MB at 100,002 (4.70 MB),
   1.059 s / +89.5 MB at 300,002 (14.10 MB) and 1.898 s / +208.1 MB at
   600,002 (28.20 MB) -- about 7x the attachment, where the bombs this file
   DOES refuse were 138 MB out of 9,109 bytes. The same 14 MB carried as one
   ordinary member is 0.000 s and +0.0 MB. No guard is added for it because
   the only cheap one would be a pre-check on the end-of-central-directory
   entry count, and that field is 16 bits: the shapes worth refusing all
   saturate it, so the check would refuse nothing it is written for.
2. **No DTD, and no encoding but UTF-8.** `_XmlPart.feed()` scans for the two
   tokens that open a DTD and refuses outright, so XXE and billion-laughs are
   rejected before expat sees them rather than relying on libexpat's
   amplification limit (which does hold, but only after ~200 MB of peak RSS --
   measured). A byte scan is only sound over bytes that are ASCII-compatible
   AND seen whole, and this paragraph used to claim both without either being
   true: expat auto-detects UTF-16 from a BOM, so a UTF-16 `word/document.xml`
   carried a DOCTYPE straight past an ASCII scan and had its entities expanded,
   and the scan ran per 64 KiB chunk, so a token straddling a chunk boundary
   was never seen whole. Both are closed in `_XmlPart`: a part that is not
   UTF-8 is refused outright (every OOXML writer emits UTF-8), and each scan
   carries the tail of the previous chunk.
3. **Every failure is `OfficePreviewError`.** A truncated zip, a `.docx` that
   is really a text file, a part that is missing, a `ParseError`, a corrupt
   deflate stream, a style name or a cell value chosen to break a conversion --
   all of them become one exception type the route turns into a "cannot
   preview" panel next to a download button that still works. Nothing here is
   allowed to reach the 500 handler, and `preview()` ends with a backstop that
   makes that a property of the module rather than of having enumerated every
   raising expression correctly.
"""

from __future__ import annotations

import logging
import lzma
import math
import re

# S405: this module's entire job is parsing XML that arrived from outside, so
# the import is the point rather than an oversight. What the rule is warning
# about -- entity expansion, external entity resolution, quadratic blowup --
# is closed at the source by `_XmlPart` below, which refuses a DTD -- and a
# part in any encoding that would hide one -- before any of those can be
# declared. The alternative the rule implies (`defusedxml`)
# is a dependency that would do exactly this, and less: it still leaves the
# "read the whole part into memory" half, which is the guard that actually
# bounds this route.
import xml.etree.ElementTree as ET  # noqa: S405, N817
import zipfile
import zlib
from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from itertools import chain
from pathlib import Path
from typing import cast

logger = logging.getLogger(__name__)

#: The OOXML namespaces this module reads. Written out rather than derived
#: from the document, because a part that declares a *different* namespace for
#: `w:p` is not a Word document this code understands and should fail the
#: "no blocks found" check below rather than be half-read.
_SPREADSHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_DOCUMENT_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
#: Markup Compatibility, the vocabulary Word wraps a shape in when it has two
#: renderings of it: `<mc:AlternateContent>` holds an `<mc:Choice>` and an
#: `<mc:Fallback>` carrying THE SAME `<w:txbxContent>`. Both are real `<w:p>`
#: elements that close, so both became blocks and a text box rendered twice.
#: Only the local name `Fallback` is read, and only to drop it.
_MC_NS = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_PACKAGE_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"

#: The wrappers ECMA-376 allows AROUND a table row or a table cell --
#: `EG_ContentRowContent` and `EG_ContentCellContent` both hold `w:sdt` and
#: `w:customXml` beside the `w:tr`/`w:tc` themselves, and a `w:sdt` carries its
#: content one level further down in `w:sdtContent`.
#:
#: `<w:sdt>` is the content control every Word form and template writes, which
#: `_cell_pieces()` already says in as many words one level down -- it handles
#: a `<w:p>` wrapped in one INSIDE a `<w:tc>`. The row and cell levels went
#: unhandled: a wrapped `<w:tc>` was skipped inside a row that rendered, so
#: every cell after it moved LEFT by one column and a date appeared under
#: "Owner"; a wrapped `<w:tr>` vanished outright, its paragraphs already
#: claimed by `_close_element()`'s `<w:tc>` arm so not even hoisted as blocks.
#: Neither set `rows_cut`/`columns_cut`, so `notes` reported the document shown
#: whole -- the same silent column shear `_merge_map()`'s docstring refuses on
#: the spreadsheet side ("a cell must never vanish under a span that is not
#: visible").
#:
#: An enumerated set and not "descend into anything": a `<w:tbl>` NESTED in a
#: cell holds `<w:tr>` elements of its own, and a search that walked into it
#: would hand the outer table the inner table's rows. Nothing here is a `w:tr`,
#: `w:tc` or `w:tbl`, so the descent cannot cross into another table; its depth
#: is bounded by `_MAX_ELEMENT_DEPTH`, the same bound that already stops
#: `_cell_pieces()`' own recursion through these wrappers.
_TABLE_WRAPPERS = frozenset({"sdt", "sdtContent", "customXml"})

#: The `<sheet>` kinds this preview has no grid for, by the last segment of
#: their relationship `Type`. A chart sheet's part resolves and exists, so
#: `_sheet_targets()` accepted it, `_read_sheet()` opened a part with no
#: `<sheetData>` at all and the macro printed "This sheet is empty." about a
#: sheet that holds a chart -- a false statement about the file, in the one
#: feature whose docstring says the gaps are said out loud rather than left
#: for a reader to find. It spent one of `_MAX_SHEETS` as well, so a real
#: worksheet was pushed off the end to make room for it.
#:
#: Matched on `Type` and never on the target's path, and only when `Type`
#: SAYS one of these: a relationship with no type, or one this table does not
#: know, is read as a worksheet exactly as before, so the failure direction is
#: the one that shows too much rather than the one that drops a real tab.
_UNDRAWN_SHEET_KINDS = frozenset({"chartsheet", "dialogsheet"})

#: `<sheet state>`: what Excel does not show. Read to REPORT and never to act
#: -- see `_SheetList.hidden`.
_HIDDEN_SHEET_STATES = frozenset({"hidden", "veryhidden"})
_OFFICE_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

#: Hard ceiling on how many DECOMPRESSED bytes one zip member may contribute.
#: The number that bounds what this route READS: a zip bomb's ratio is
#: irrelevant if the reader stops at 4 MiB, and unlike a declared-size
#: pre-check it is a property of what we did, not of what the file said about
#: itself. Sheets and documents usually stop far earlier -- the walkers quit
#: feeding the parser once their caps are met.
#:
#: The parenthetical here used to say the lie a pre-check would believe is a
#: forged LOCAL header, "though `zipfile` catches that with a CRC error", and
#: both halves were wrong. `ZipFile.open()` reads the local header only to
#: skip it and to compare the NAME; every size and CRC it uses comes from the
#: CENTRAL directory, which is also all a Python pre-check could ever consult.
#: Measured: forging the local header's compressed or uncompressed size to 4
#: or to 1 GiB, or its CRC, changes nothing and raises nothing -- all four
#: preview cleanly. The CRC error described belongs to a CENTRAL-directory
#: lie, which is where `_read_capped()`'s own handler comment puts it.
#:
#: It is NOT on its own the number that bounds the route, which this comment
#: used to claim: bytes read and work done are different quantities, and a
#: `<mergeCell>` costs 38 bytes to store and can name 17 billion cells. The
#: display budgets below are what bound the second, and `_merge_map()` spends
#: them rather than the file's own arithmetic.
_MEMBER_BYTE_LIMIT = 4 * 1024 * 1024

#: The same ceiling for a workbook's INDEX parts -- `xl/sharedStrings.xml`,
#: `xl/styles.xml`, `xl/workbook.xml` and its `.rels`. They are the four parts
#: no display budget reaches: `_read_sheet()` streams and stops early, but
#: three of these go through `_read_capped()` straight into `_elements()`,
#: which materialises the whole ElementTree, and only THEN is a cell budget
#: consulted. (This line said "the three parts" while listing four, and said
#: all four take that route: `_shared_strings()` -- the largest of them, and
#: the one that motivated this constant -- was rewritten to stream through
#: `_XmlPart` with `element.clear()` in the same commit that added the limit,
#: so what bounds it is this number and not `_read_capped()`.) `_MAX_CELLS` is
#: 24,000 and `_MAX_SHEETS` is 4, and neither of them bounds a 4 MiB
#: shared-string table: measured, a **13,565-byte** workbook whose sheet holds
#: one cell and whose `sharedStrings.xml` decompresses to 4 MiB of `<si>` took
#: `office.preview()` 0.95 s and a **97.8 MB** allocation peak to render that
#: one cell.
#:
#: Bytes ARE the right unit here, unlike on the sheet side: an index part's
#: work is one entry per entry it stores, so nothing in it can declare a
#: quantity that costs more than it spends (a `<mergeCell>`'s 38 bytes naming
#: 17 billion cells is the shape that makes bytes the wrong unit, and there is
#: no such attribute in any of these four). 512 KiB is ~150x the largest of
#: them in the vault (`xl/styles.xml` at 3,524 bytes) and the same bound the
#: read already had, three orders of magnitude lower.
#:
#: What it costs when it binds, and ALL FOUR are reported, which for one round
#: only the shared table was: a shared table cut here shows blank cells for the
#: strings past the cut (Excel assigns shared-string indexes in first-use
#: order, so the low indexes are the first sheet's -- the part a preview
#: shows); a `xl/styles.xml` cut before `</cellXfs>` leaves the workbook with
#: NO number formats, so every date renders as its serial, which
#: `_format_kinds()` calls "a different fact" rather than an approximation; and
#: a cut in `xl/workbook.xml` or its `.rels` loses whole SHEETS. The other
#: three flags were dropped on the floor by their callers -- `_read_capped()`
#: returns one and nobody read it -- so `_read_spreadsheet()` now says out loud
#: that reading stopped in each case, rather than leaving a column of blanks,
#: a column of serials or a missing tab to be read as the file's own.
_INDEX_BYTE_LIMIT = 512 * 1024

#: How much of a part is decompressed per turn of the streaming walkers. Also
#: the unit the DTD scan has to survive: see `_XmlPart`.
_CHUNK_BYTES = 64 * 1024

#: The slice `_elements()` feeds the parser, which is the GRANULARITY of
#: `_MAX_INDEX_ELEMENTS` and nothing else: a cap tested between slices admits
#: one slice more than it says, so the overshoot is whatever a slice can hold.
#: An eighth of `_CHUNK_BYTES` and not `_CHUNK_BYTES` itself, because 64 KiB of
#: `<a>` is ~21,800 elements -- comparable to the cap, so the worst shape built
#: nearly twice the cap and 13.9 MB with it, over `_SHEET_COST_CEILING`. At
#: 8 KiB the overshoot is ~2,700. An index part is at most `_INDEX_BYTE_LIMIT`,
#: so this is at most 64 `feed()` calls, and the DTD scan carries its tail
#: across every one of them exactly as it does for a 64 KiB chunk.
_INDEX_CHUNK_BYTES = 8 * 1024

#: -- what the PARSE may build --------------------------------------------------
#:
#: `_MEMBER_BYTE_LIMIT` bounds bytes READ and these three bound the tree those
#: bytes become, which is a different quantity by a factor this module measured
#: at 15x-35x. Its own docstring already claims both ("nothing is ever `read()`
#: whole, and nothing is ever *expanded* whole either"), and for several rounds
#: the second half rested entirely on the display caps -- which cannot fire on
#: a part that contains none of the elements they count:
#:
#: * a worksheet of 419,430 `<a b="1"/>` elements inside `<sheetData>` is a
#:   **9,109-byte** attachment. `truncated` is set by the ARRIVAL of a `<row>`,
#:   so a part with no `<row>` in it meets no cap at all: measured, 138,381,127
#:   bytes of traced heap and 5.7 s of one unauthenticated GET, answering a
#:   fragment that says the sheet is empty;
#: * 28,000 `<w:sectPr>`-bearing paragraphs are **16,653 bytes** and 39,584,679
#:   bytes of heap -- 6.3x `_DOCUMENT_COST_CEILING`, and the `.docx` half of the
#:   same hole: `_MAX_BLOCKS` counts BLOCKS and such a paragraph produces none;
#: * 9 paragraphs x 10,000 bold-italic runs are **16,062 bytes** and 46,927,101
#:   bytes; the run COUNT was bounded by nothing but the byte limit.
#:
#: The unit is the element, because the element is what the peak is made of:
#: measured across those three shapes, an `ElementTree` node costs 270-330
#: bytes here, so these numbers ARE the heap ceiling this module claims,
#: stated in the quantity the parser produces.
#:
#: `_MAX_LIVE_ELEMENTS` is what one worksheet may leave STANDING -- drained and
#: not yet freed. Standing and not drained, because `_stream_sheet()` clears
#: every `<row>` the moment it has read it, so a 1,000-row sheet holds its rows'
#: shells and one row's cells rather than the whole sheet; what it cannot free
#: is the `<mergeCell>` list `_collect_merge()` keeps for `_merge_map()`, and
#: that is what sets the number. 24,000 is `_MAX_CELLS`, the most merges a
#: window this size could ever honour, and it leaves every real and hostile
#: shape untouched: measured, the busiest sheet in the vault drains 6,924
#: elements, a 600-row x 40-column sheet carrying 12,000 merges stands well
#: under it, and the junk sheet above stops at 9,401,656 bytes instead of
#: 138,381,127.
#:
#: `_MAX_DOCUMENT_ELEMENTS` is the same count on the document walk, which frees
#: only what `_trim_row()` frees: a `<w:tbl>` stays reachable from `pending`
#: until the walk ends, since an outer table may still claim it. 24,000 admits
#: the biggest table this preview DRAWS -- `_MAX_TABLE_ROWS` x `_MAX_COLUMNS`
#: cells of `<w:tc><w:p><w:r><w:t>`, four elements apiece, which is why
#: `_trim_row()` frees the rows past the row cap as well as the cells past the
#: column one -- plus `_MAX_BLOCKS` paragraphs of prose at ~40 elements each.
#: It is ~11x the largest document in the vault (2,096 elements).
#:
#: `_MAX_ELEMENT_DEPTH` is the one an element COUNT cannot express, and the
#: nested-table shape above is why: end events arrive innermost-first, so
#: 90,000 levels of `<w:tbl><w:tr><w:tc>` drained 8,086 elements while holding
#: 72,283,740 bytes. `_XmlPart(track_depth=True)` counts start events so the
#: chain is bounded while it is still open. 64 is 7x the deepest document
#: in the vault (9) and comfortably past the ~17 levels `_MAX_TABLE_DEPTH`'s
#: own nesting reaches; it is checked once per 64 KiB chunk like every other
#: cap here, so what it actually admits is one chunk more.
_MAX_LIVE_ELEMENTS = 24_000
_MAX_DOCUMENT_ELEMENTS = 24_000
_MAX_ELEMENT_DEPTH = 64

#: The same rule for the three parts that do NOT stream: `xl/workbook.xml`,
#: `xl/_rels/workbook.xml.rels` and `xl/styles.xml` go through
#: `_read_capped()` straight into `_elements()`, and the two bounds above went
#: to the streaming walkers only. `_INDEX_BYTE_LIMIT`'s own comment claimed
#: bytes were the right unit here on the ground that "an index part's work is
#: one entry per entry it stores" -- which is true of the entries this reader
#: LOOKS for and says nothing about the rest of the part: 512 KiB of `<a/>`
#: is a 1,674-byte `.xlsx` that peaked at **21,350,460 bytes** to render one
#: correct cell, 52,000 `<a b="1"/>` at 22,025,006, and 85,000 nested `<a>` at
#: **28,446,007** -- 2.4x `_SHEET_COST_CEILING`, with every clause of the grid
#: invariant green and `notes` reporting the workbook shown whole. The
#: expansion factor measured here is 55x, in the same range this module has
#: measured elsewhere (15x-35x), which is the paragraph that refutes it.
#:
#: Counted as elements BUILT -- closed plus still open -- and not as elements
#: drained, because an end-event reader sees nothing at all until the deepest
#: element of an opening chain closes; that is the nested case above, and it
#: is why `_elements()` asks for start events. Checked once per
#: `_INDEX_CHUNK_BYTES` SLICE -- 8 KiB, and NOT the 64 KiB every other cap
#: here is checked at -- so what it admits past the cap is one 8 KiB slice,
#: at most ~2,730 elements. This line said "once per 64 KiB chunk like every
#: other cap here" and was wrong at birth: `_INDEX_CHUNK_BYTES` was added in
#: the same commit precisely to stop `_elements()` feeding 64 KiB, so the
#: sentence described the design that commit rejected. Re-measured on 512 KiB
#: of `<a/>` -- `_INDEX_BYTE_LIMIT` filled with self-closing elements:
#: **24,575** come back, 575 past the cap. Fed in 64 KiB chunks instead, the
#: same input builds 32,767 -- an overshoot of 8,767, fifteen times as much,
#: which is the headroom a reader budgeting off the old sentence believed in.
#: 24,000 is the same number the two walkers use: the largest index part in
#: the vault is `xl/styles.xml` at 3,524 bytes, which is a few dozen elements.
_MAX_INDEX_ELEMENTS = 24_000

#: What `zipfile` raises while opening or decompressing a member, in one place
#: because EVERY site that touches a member needs the same list and each one
#: that hand-wrote its own was missing something: `zlib.error` first -- a
#: corrupt deflate stream (an interrupted Dropbox sync is enough) escaped the
#: streaming readers as an unhandled exception and 500ed the route -- and then
#: `ValueError` at the three `archive.open()` sites, which is reachable because
#: `ZipFile.open()` decodes the LOCAL header's filename as UTF-8 whenever that
#: header's flag bit 11 is set, so invalid bytes there raise
#: `UnicodeDecodeError` out of the open itself. **The rule is that no site
#: writes its own tuple**, which is why the three that want `KeyError` too
#: spread this one rather than restating it, and why the count that used to be
#: written here ("three call sites") is not: it rotted the moment a fourth
#: site appeared. `RuntimeError` covers an encrypted member and, through
#: `NotImplementedError`, an unsupported compression method or a
#: central-directory record whose `version needed to extract` byte exceeds
#: `zipfile.MAX_EXTRACT_VERSION`; `ValueError` a closed/unseekable handle;
#: `lzma.LZMAError` a corrupt ZIP_LZMA (method 14) member, which derives from
#: `Exception` directly and so is caught by nothing else here -- the same shape
#: as the `zlib.error` gap, one compression method over.
_MEMBER_READ_ERRORS = (
    zipfile.BadZipFile,
    OSError,
    RuntimeError,
    EOFError,
    ValueError,
    zlib.error,
    lzma.LZMAError,
)

#: How much of a workbook/document a modal is worth. These are display
#: budgets, not safety limits (`_MEMBER_BYTE_LIMIT` is the safety limit): a
#: reader scrolling a 30,000-row export inside a dialog is not the feature.
#: Exceeding one is reported in `Preview.notes`, never silently swallowed.
#:
#: **The budget that actually binds is `_MAX_CELLS`, and it is workbook-wide.**
#: The per-sheet ceilings used to be the only limit and they multiplied: 4
#: sheets x 200 rows x 30 columns is 24,000 cells, and the cost of this route
#: is per cell, not per sheet. Measured on this machine, a 4-sheet synthetic
#: whose sheets are all bigger than the caps: at 200/30 it answers in 145-252
#: ms with a 467 KB fragment; raising the per-sheet ceilings alone to 1000/50
#: takes the same file to 200,000 cells, 1,346 ms and a 3.98 MB fragment --
#: an 8.5x regression on an unauthenticated GET, in the one process that
#: serves every page of the wiki (AGENTS.md, "One worker, one process, per
#: `WIKI_ROOT`"). So the shared budget is pinned to exactly what the old caps
#: could already cost, and the per-sheet ceilings are raised behind it to stop
#: being the primary limit: a single-sheet workbook now renders far more than
#: 200 rows while the worst case is unchanged BY CONSTRUCTION rather than by
#: hoping no one has four big sheets.
#:
#: **The unit is `grid_cells()` -- what the macro EMITS, not what the reader
#: read.** That distinction is the whole of the claim, and the first version
#: of this budget did not make it: it charged `len(cells)` off each `<row>`
#: while the fragment emits `len(row.cells) + row.padding`, so a ragged sheet
#: (one 40-column row, then 899 one-cell rows) paid 900 and rendered 35,960.
#: Four of them rendered 160,000 cells out of a 34,626-byte attachment --
#: 6.6x this number, with `truncated` false on every sheet, so `notes` told
#: the reader the workbook was shown whole. It was; it just cost 6.6x what
#: this line promised. "By construction" is now literally true: every row is
#: padded to the sheet's width, so the grid's area is `rows x columns`, and
#: `_apply_merges()` clips the rows to `budget // columns`.
#:
#: `_MAX_COLUMNS` is 40 because the widest sheet in the vault is 38 columns
#: (`2026-집행원장.xlsx`, `월별 집행 상세`) and was losing 8 of them; with 40
#: and the shared budget, that workbook renders complete -- re-measured
#: 2026-08-27, 5,485 cells (`grid_cells()` over its four sheets) and a
#: 181,553-byte fragment in ~27 ms. This line said 5,388 cells for one round
#: and `_MAX_GRID_TEXT`'s comment inherited the number verbatim; it is the
#: count of cells this preview EMITS, so `grid_cells()` is what states it.
#:
#: **That sheet is a fixture, not a reader's file.** From 2026-08-27
#: (`4475cee`) until 2026-09-01 this line called it "the vault's widest REAL
#: sheet", and REAL was the false word. Read the `docProps` out of the files:
#: all three `.xlsx` under `wiki_data/attachments/` are
#: `<dc:creator>openpyxl</dc:creator>` (`Microsoft Excel Compatible /
#: Openpyxl 3.1.5`) and both `.docx` are `<dc:creator>python-docx</dc:creator>`
#: with `<dc:description>generated by python-docx</dc:description>`. Every zip
#: member in all five is stamped 2026-08-26; this project wrote them for the
#: one page that references them, `첨부 미리보기 샘플.md`, whose last line says
#: the page and everything under `attachments/` may be deleted. `wiki_data/` is
#: gitignored, so none of it is in the repository at all. Every "the vault's
#: largest/deepest/widest ..." ratio in this file is measured against those
#: five files, this one included. They are a sound LOWER bound -- a preview
#: that clips the files the project ships with is broken on day one -- and
#: they are not evidence about the shape of a reader's spreadsheet. **The day
#: to re-measure every one of those ratios is the day the first Office
#: attachment this project did not write arrives.**
#:
#: What that does not license is treating 40 as a number nobody depends on.
#: The fixture fixes the FLOOR; the ceiling is an adversarial-file bound, and
#: `_read_row()`'s cut at column 40 is the only one of its uses the 38 speaks
#: to. Four others move with it and are not about the vault: `_grid_span()`
#: clamps a `<w:gridSpan>` to it, `_table_block()`/`_trim_row()` cut a Word
#: table row at it, the merge and row read windows are its product with the
#: row count (`max(1, len(rows)) * _MAX_COLUMNS`, in `_merge_map()` and
#: `_collect_merge()`), and `_MAX_TABLE_CELLS` is three times it x
#: `_MAX_TABLE_ROWS`. Raising this constant moves four hostile-input bounds in
#: one edit, none of which a demo file was ever asked about.
_MAX_SHEETS = 4
_MAX_ROWS = 1000
_MAX_COLUMNS = 40
_MAX_CELLS = 24_000
#: What a later sheet is guaranteed even if an earlier one is enormous. The
#: budget is spent in reading order, and with sheet TABS an exhausted budget
#: is no longer a shorter page -- it is a tab that opens onto nothing, which
#: is the silent-failure shape this module's `notes` policy exists to refuse.
#: Every sheet gets at least this many cells; the first sheet simply cannot
#: spend the reserve the others are holding.
_MIN_SHEET_CELLS = 2_000
_MAX_BLOCKS = 400
_MAX_TABLE_ROWS = 100
#: What EVERY Word table in one document may add up to, in `<td>` elements --
#: the document twin of `_MAX_CELLS`, and the same lesson arriving on the other
#: half of this module. `_MAX_TABLE_ROWS` x `_MAX_COLUMNS` bounds ONE
#: `<w:tbl>` at 4,000 cells and `_MAX_BLOCKS` allows 400 blocks, so the grid
#: the fragment emits was `blocks x rows x cells-in-row` with nothing counting
#: the product: measured, 125 tables of 100 rows x 40 `<w:tc/>` is an
#: **18,703-byte** attachment that rendered **500,000** `<td>` in a
#: 4,621,938-byte fragment and 103.7 MB of traced heap, with `notes`
#: reporting the document shown whole because 125 < 400. That is the identical
#: "per sheet it multiplies by `_MAX_SHEETS`" mistake `_MAX_CELLS`' own comment
#: records, so it gets the identical answer: ONE budget for the document,
#: spent in the unit the macro emits, and the walk stops feeding the parser
#: when it runs out -- which is also what keeps the READ bounded, since a
#: table that is never reached is never parsed.
#:
#: 12,000 is three times `_MAX_TABLE_ROWS` x `_MAX_COLUMNS` -- three full
#: tables at the biggest one this preview will draw -- and 50x the vault's
#: most table-heavy document (`2026-상반기-운영보고서.docx`, ten tables,
#: 240 cells). It is picked at three and not at the grid's 24,000 because the
#: READ has to fit under `_DOCUMENT_COST_CEILING` too, and a ceiling clause the
#: code cannot pass is the kind of guard round 49 found decorative. This line
#: carried the 2026-08-27 pair (6,770,726 against a then-6,291,456 ceiling, and
#: 3,331,274) and both numbers moved when the parse bounds above landed;
#: re-measured 2026-08-28 on the same 18,703-byte 125-table shape, 24,000 cells
#: peaks at **6,274,702** bytes of traced heap and 12,000 at **4,630,744**,
#: against a ceiling that is now an absolute 8,000,000.
_MAX_TABLE_CELLS = 12_000
#: How far `_cell_pieces()` descends into tables nested inside table cells.
#: A bound in front of the work, because how deeply a `.docx` nests its tables
#: is a quantity the FILE chooses and the descent is recursive. Four is deeper
#: than any layout a reader is reading; past it the inner table's text is
#: dropped, which is the same trade every other cap here makes.
_MAX_TABLE_DEPTH = 4
#: One cell/run holding megabytes of text is a legitimate shape (a pasted
#: log), and pushing it into the modal helps nobody. Truncation is marked with
#: an ellipsis so it cannot be mistaken for the whole value.
_MAX_TEXT = 2000

#: What the WHOLE WORKBOOK's cell text may add up to, in characters -- the
#: unit the fragment emits -- and the third quantity the grid needs a budget
#: for. `_MAX_CELLS` (24,000) bounds the grid's AREA and `_MAX_TEXT` (2,000)
#: bounds ONE cell; their product is 48 MB, and nothing counted it. Measured:
#: one 2,000-character shared string referenced by every one of 24,000 cells
#: (a `<c t="s"><v>0</v></c>` is 21 bytes) rendered a **48,250,816-byte**
#: fragment out of a 48,907-byte attachment, with every clause of the grid
#: invariant green and `notes` reporting the workbook shown whole -- it WAS
#: shown whole, it just cost 48 MB, which is the same "the budget's unit is
#: not the output's unit" shape this module keeps having. The amplifier lives
#: in `xl/sharedStrings.xml`, a different zip member from the sheets, so
#: `_MEMBER_BYTE_LIMIT` cannot see the product either.
#:
#: 200,000 characters is **5.6x** the text of the largest workbook in the
#: vault, and this line said ~40x for one round -- a ratio nobody had
#: charged the budget to find out. Instrumenting `_TextBudget.take()` over
#: `2026-집행원장.xlsx` (5,485 cells, `grid_cells()`): it spends 35,491
#: characters, so the headroom over the vault's ledger is 5.6x and lowering this
#: constant sixfold would start cutting the vault's own file at ellipses. The
#: worst hostile shape measures 474,825 characters of fragment against it
#: (`_HOSTILE_SHEETS`, rendered through the real macro). Spent workbook-wide
#: for the same reason `_MAX_CELLS` is: per sheet it multiplies by
#: `_MAX_SHEETS`.
_MAX_GRID_TEXT = 200_000

#: What ONE paragraph may contribute, and the reason it is a separate number
#: from `_MAX_TEXT`. `_MAX_TEXT` clips a RUN; nothing bounded how many runs a
#: `<w:p>` has but `_MEMBER_BYTE_LIMIT`, and `_MAX_BLOCKS` counts paragraphs,
#: so a document of three paragraphs is under every cap this module had while
#: still reaching the template as megabytes of text. Measured on a
#: **5,914-byte** `.docx` of three paragraphs x ~700 runs: the fragment was
#: **1,155,029 characters** and the paper it renders on is 411,896px tall --
#: 478 pages of one continuous sheet, with `notes` reporting the document
#: shown whole because 3 < 400.
#:
#: That was already wrong before anything drew a page boundary; drawing one
#: makes it worse, because the client-side paginator's cost is driven by
#: PAGES and LINES rather than by blocks. It is the same bug class as every
#: instance above it in this file, in its third shape -- the budget's unit
#: (`_MAX_BLOCKS`, paragraphs) is not the output's unit (characters on paper)
#: -- and this line carried a COUNT of them ("the eight above") until round 49
#: added `_MAX_TABLE_CELLS` above it and the count went stale in the same
#: commit. It is bounded the way `_take()` is: in front of the work, by
#: abandoning the run loop, not by clipping the result afterwards. It is not
#: the whole of the document's text budget either -- see `_MAX_DOCUMENT_TEXT`,
#: which is the same lesson one level up. 20,000 characters is about
#: seven pages of prose in a single paragraph, which no document has and
#: every reader would rather see truncated than wait for.
_MAX_PARAGRAPH_TEXT = 20_000

#: What the WHOLE DOCUMENT's text may add up to, in characters -- the exact
#: twin of `_MAX_GRID_TEXT`, and the same product left uncounted one more
#: time. `_MAX_BLOCKS` (400) counts paragraphs and `_MAX_PARAGRAPH_TEXT`
#: (20,000) bounds ONE of them; their product is 8,000,000 characters of
#: SOURCE text, and the fragment emits ESCAPED characters, so markupsafe turns
#: one `"` into `&#34;` -- five out of one. Measured: a **17,045-byte** `.docx`
#: of 400 paragraphs x 10 runs x 2,000 apostrophes answered a
#: **21,005,951-character** fragment from one unauthenticated GET, with
#: `notes` saying only that the document is longer than 400 paragraphs. Table
#: cells are the same product again (`_MAX_TABLE_CELLS` x `_MAX_TEXT` is 24
#: million), so ONE budget covers both, spent document-wide for the reason
#: `_MAX_GRID_TEXT` is spent workbook-wide.
#:
#: 200,000 characters is **38.9x** the text of the largest document in the
#: vault -- `2026-상반기-운영보고서.docx`, 72 blocks, which spends 5,140 of
#: this budget (instrumented, `_TextBudget.spend`/`take`) -- and about a
#: hundred pages of body text. Spent IN FRONT of the work in both places: a
#: paragraph's run loop takes the smaller of this and `_MAX_PARAGRAPH_TEXT`,
#: and a table cell's `_take()` limit is the smaller of this and `_MAX_TEXT`,
#: so the characters past the budget are never concatenated.
_MAX_DOCUMENT_TEXT = 200_000

#: Excel's day-zero. 1899-12-30 rather than 1900-01-01 because serial 60 is
#: the day that does not exist (Excel keeps Lotus 1-2-3's 1900-leap-year bug),
#: and offsetting the epoch by two days is how every implementation absorbs it
#: for dates AFTER that. This line used to end "-- which is every date anyone
#: stores", and that was the whole of a silent off-by-one: below serial 61 the
#: two-day offset is one day too many, so serial 1 rendered 1899-12-31 where
#: Excel shows 1900-01-01, serial 59 rendered 1900-02-27 against Excel's
#: 1900-02-28, and serials 59 and 60 rendered the SAME date. `_format_number()`
#: carries the correction and `_EXCEL_PHANTOM_DAY` the one date `datetime`
#: cannot hold; the epoch itself stays what every serial from 61 on needs.
#: Naive on purpose: a spreadsheet serial carries no timezone, and attaching
#: one here would invent a fact the file does not contain.
_EXCEL_EPOCH = datetime(1899, 12, 30)

#: The first serial the epoch above is correct for, and the serial of the day
#: Excel invents. 1..59 are one day later than `_EXCEL_EPOCH + days`; 60 is
#: 29 February 1900, a date that never happened and that `datetime` therefore
#: refuses to hold, so it is rendered from this string rather than computed.
#: 61 (1900-03-01) and everything above it need no correction at all.
_EXCEL_LEAP_SERIAL = 60
_EXCEL_PHANTOM_DAY = "1900-02-29"

#: Built-in `numFmtId`s that mean "this number is a date and/or a time"
#: (ECMA-376 §18.8.30's implied formats). 27-36 and 50-58 are the CJK
#: calendar formats -- worth having by name in a wiki whose content is
#: substantially Korean.
_DATE_FORMAT_IDS = frozenset({14, 15, 16, 17, 22, *range(27, 37), *range(50, 59)})
_TIME_FORMAT_IDS = frozenset({18, 19, 20, 21})
_PERCENT_FORMAT_IDS = frozenset({9, 10})

#: ECMA-376's three ELAPSED formats (45 `mm:ss`, 46 `[h]:mm:ss`, 47
#: `mmss.0`). A separate family from the clock times above, and they were in
#: with them for one round: a duration is a SPAN and a clock time is a point
#: on a dial, so `strftime("%H:%M:%S")` throws the integer day part away and
#: 1.25 -- thirty hours -- rendered as `06:00:00`. That is not an
#: approximation of what Excel shows (`30:00:00`), it is a different number,
#: which is the distinction `_format_kinds()`' docstring uses to justify
#: converting anything at all.
_ELAPSED_FORMAT_IDS = frozenset({45, 46, 47})

#: The same family in a CUSTOM `formatCode`: Excel spells "elapsed" by putting
#: the leading unit in brackets (`[h]:mm:ss`, `[mm]:ss`). Matched BEFORE
#: `_FORMAT_LITERAL_RE` strips the bracketed sections, since that strip is
#: what made `[h]:mm:ss` read as an ordinary time; quoted literals come off
#: first so `#,##0" [h]"` is still prose.
_FORMAT_QUOTED_RE = re.compile(r'"[^"]*"|\\.')
_ELAPSED_CODE_RE = re.compile(r"\[[hms]+\]", re.IGNORECASE)

#: A custom `formatCode` says "date" by containing an unquoted y/d and "time"
#: by containing h/s. What must be stripped BEFORE that test are the parts of
#: the grammar that carry arbitrary letters without meaning them: quoted
#: literals (`#,##0" days"` -- the `d` there is prose), the bracketed
#: colour/locale/condition sections Excel allows (`[Red]`, `[$-412]`), and
#: backslash-escaped single characters. Without the strip, a currency format
#: with a locale tag reads as a date.
_FORMAT_LITERAL_RE = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')

#: `A12` -> column letters + row number. A cell with no `r` attribute at all
#: is legal (Excel omits it in some exports); those fall back to "next column
#: in this row", which is what the attribute would have said anyway.
#: Bounded at ECMA-376's own address space -- `XFD1048576` is the last cell
#: Excel has -- rather than at `+`, because unbounded is what a hostile file
#: reads it as. Two things went through this regex: `int()` on a 5,000-digit
#: row number raises (CPython refuses a string of more than 4,300 digits) and
#: reached the route as a 500, and `_column_index()` is quadratic in the
#: number of letters, so a 400,000-letter reference cost 18.5 s of bignum
#: arithmetic. Anything longer than a real reference is not one, and both
#: callers already have a "this is not a cell reference" branch.
_CELL_REF_RE = re.compile(r"^([A-Za-z]{1,3})([0-9]{1,7})$")

#: `<row r="12">` -> 12, under the SAME bound `_CELL_REF_RE` already puts on a
#: cell reference's row half, because it is the same quantity read from a
#: different attribute. It was left unbounded when the row-number gutter
#: landed, and a bare `int()` is not a bound: `int()` only refuses above
#: CPython's 4,300-digit int/str limit, which is not a number anyone here
#: chose. Measured on this branch before this regex: 4 sheets x 1200 rows of
#: `<row r="9"*4000>` zips to 31,502 bytes and rendered a **16,250,618-byte**
#: fragment in 346 ms of parse plus 608 ms of Jinja -- 35x the worst case
#: `_MAX_CELLS` exists to pin, out of an attachment that costs one cell of
#: that budget per row. The gutter is an ADDRESS, so the same file could also
#: write `r="0"` and `r="-5"` and have a preview show a reader row `0` and row
#: `-5`, which no spreadsheet has.
_ROW_REF_RE = re.compile(r"^[0-9]{1,7}$")

#: ECMA-376's last row (`XFD1048576` is the last cell Excel has). What makes
#: `_row_number()`'s output a real address rather than whatever the file said.
_MAX_ROW_NUMBER = 1_048_576

#: Every remaining count a workbook DECLARES -- a shared-string index, a
#: cell's `s`, a `numFmtId`, a `fontId` -- read through `_declared_count()`.
#: The rule is `_ROW_REF_RE`'s, stated there and left unapplied here for
#: several rounds: a bare `int()` is not a bound. It refuses only above
#: CPython's 4,300-digit int/str limit, which is not a number anyone here
#: chose, and on the way there it accepts three spellings no schema admits --
#: PEP 515 underscores (`int("1_0") == 10`), surrounding whitespace, a leading
#: sign -- plus every Unicode decimal digit, so `<v>１２</v>` (U+FF11 U+FF12)
#: and `<v>١٢</v>` (Arabic-Indic) both selected shared string 12 (measured).
#: None of those is an index in any spreadsheet reader's terms, and each one
#: put a real value from elsewhere in the workbook into a cell that does not
#: name it. Seven digits is `_ROW_REF_RE`'s own width: past a million entries
#: no index here can be reached anyway.
_COUNT_RE = re.compile(r"^[0-9]{1,7}$")

#: `Heading3` -> level 3, anchored, ASCII-only and length-bounded. The gate
#: this replaces was `lowered.startswith("heading") and lowered[7:].isdigit()`
#: in front of an `int()`, and `str.isdigit()` is true for code points `int()`
#: refuses: a `.docx` whose style was `Heading` + U+00B2 (a superscript two)
#: raised `ValueError` out of the route as a 500. A style of 4,300+ ASCII
#: digits did the same, from the same `int()`. A style name that is not one of
#: `Heading1`..`Heading999` is simply not a heading, which is the branch that
#: was always there.
_HEADING_STYLE_RE = re.compile(r"heading([0-9]{1,3})")

#: The three paragraph styles that are not headings and are not body text.
#: Matched by SET MEMBERSHIP, case-folded, so a style name the file invents
#: produces no class at all -- nothing from the file reaches the output, and
#: no number is read from any of them. `Title` is here because the vault's own
#: `2026-상반기-운영보고서.docx` carries `<w:pStyle w:val="Title"/>` and had no
#: branch: the document's own title rendered as an ordinary paragraph,
#: indistinguishable from the sentence under it.
_TITLE_STYLES = frozenset({"title"})
_SUBTITLE_STYLES = frozenset({"subtitle"})
_QUOTE_STYLES = frozenset({"quote", "intensequote"})

#: `<w:numPr><w:ilvl w:val="2"/>` -> list depth 2, under the same rule every
#: other count the file declares is read by: a regex FIRST, then a clamp. A
#: bare `int()` is not a bound -- it refuses only above CPython's 4,300-digit
#: limit -- and this number decides how many `<ul>` elements the macro opens.
#: `_MAX_LIST_DEPTH` is 8 because that is ECMA-376's own `ilvl` maximum, so a
#: file cannot ask for a nesting Word itself could not have written.
_LIST_LEVEL_RE = re.compile(r"^[0-9]{1,3}$")
_MAX_LIST_DEPTH = 8

#: The paragraph styles Word DRAWS A MARKER for, matched whole and case-folded
#: like `_TITLE_STYLES` above. `ListBullet`/`ListNumber` (and their `2`..`5`
#: depth variants) are the two built-in styles that carry numbering of their
#: own; every other built-in name beginning with "list" -- `ListParagraph`,
#: `List`, `List2`, `ListContinue` -- is an INDENT style and draws no marker
#: at all. This used to be `style.lower().startswith("list")`, which made a
#: bullet out of every one of them: `ListParagraph` with no `<w:numPr>` is
#: what Word and every converter apply to pasted or imported indented prose,
#: and a paragraph of ordinary text came out as a one-item list. The note this
#: preview prints ("List markers are this preview's own; the file's own
#: numbering is not read") covers a marker of the wrong KIND -- it does not
#: cover a marker where the file has none.
_LIST_STYLE_RE = re.compile(r"list(bullet|number)[0-9]?")

#: -- page setup ---------------------------------------------------------------
#:
#: `<w:sectPr><w:pgSz w:w= w:h=>` / `<w:pgMar w:top= w:right= w:bottom=
#: w:left=>`, in twips (1/1440 in). This module used to refuse to read them at
#: all, on the ground that a number the file declares must not reach layout.
#: What made that refusal wrong is that the sheet was a fixed US-Letter
#: portrait page ANYWAY -- so for a file that says A4 landscape the fixed
#: geometry is the LESS truthful of the two, and once page boundaries are
#: drawn a wrong page size stops being a typographic slip and becomes a wrong
#: page COUNT on screen. (The vault's own report declares Letter with 1.25in
#: side margins and rendered at 1in.)
#:
#: **What reaches the fragment is a class name, never a number.** The read is
#: bounded (below), and then it is QUANTIZED: the page dimensions have to
#: match one of `_PAPERS` and the margins are rounded to a quarter inch inside
#: `_MIN_MARGIN_STEPS`..`_MAX_MARGIN_STEPS`. What the macro emits is
#: `office-pg-a4-land office-pmv-4 office-pmh-5` -- a literal drawn from a
#: frozen set plus two small integers this server counted -- and the pixel
#: values live in `office.css`, written by hand. So the closed set that
#: `tests/test_office_preview.py`'s `_DOCUMENT_ATTRIBUTE_SHAPES` enumerates
#: grows by one enumerated shape and NOT by "a file-derived integer in a
#: `style=` attribute", which is a genuinely new kind of sink: Jinja's
#: autoescape closes the HTML container completely and provides no defence at
#: all inside a CSS one (`816;background:url(https://evil.example/x)` is
#: emitted verbatim and the browser makes the request -- measured), so the
#: whole safety of that shape would rest on a Python bound with nothing under
#: it. A class name cannot carry a value at all.
#:
#: The cost of quantizing is stated rather than hidden: a page this preview
#: has no paper for falls back to its own sheet and `notes` says so, and the
#: margins are the file's own only to the nearest quarter inch -- which the
#: note also says. Every common value (0.5, 0.75, 1, 1.25, 1.5, 2 in) is
#: exact; 2cm lands on 0.75in, 3.6px out per side.
#:
#: A twips measure, by SHAPE, before `int()`. `[0-9]` and not `\d`, because
#: `\d` matches U+FF11 FULLWIDTH DIGIT ONE and `int("１２２４０")` is 12240;
#: `int()` on its own is worse still, since it also takes underscores
#: (`int("1_2_2_4_0") == 12240`, PEP 515) and surrounding whitespace, and
#: refuses only above CPython's 4,300-digit limit -- which is this module's
#: recurring lesson, not a bound anyone here chose. The optional sign is
#: because `w:top`/`w:bottom` are `ST_SignedTwipsMeasure`: Word writes a
#: negative body margin for a header that overlaps the text. It is matched so
#: that such a value is recognised as a MEASURE and refused as a margin (see
#: `_twips`), rather than falling out of the regex as though the attribute
#: were malformed -- the two reach the same rejection, and only one of them
#: says what the file actually holds.
_TWIPS_RE = re.compile(r"^-?[0-9]{1,7}$")

#: The quantum a margin is rounded to, and the range it must land in: a
#: quarter inch, 0.25in..2.00in. `office.css` carries one rule per step.
_MARGIN_STEP_TWIPS = 360
_MIN_MARGIN_STEPS = 1
_MAX_MARGIN_STEPS = 8

#: How far a declared page may sit from a named paper and still be it. Two
#: pixels: writers disagree about A4 by a twip or two (11906 vs 11907).
#:
#: **With the 1in..22in range gate gone this is the ONLY thing between a
#: file-declared `<w:pgSz>` and a paper class the stylesheet lays out with**,
#: so it is pinned in both directions by
#: `test_the_paper_tolerance_is_two_pixels_and_not_a_twip_more`, with the
#: numbers written out rather than computed from this constant. Loosening it
#: does not fall back -- it draws a page that is neither the file's nor the
#: preview's on the stylesheet's sheet, under a note saying the page size is
#: the file's own, and the client paginator then divides by the wrong measure.
#: That is the third number `_page_setup()`'s "reject, never clamp" paragraph
#: refuses, arriving through the one door that paragraph does not guard.
#:
#: `_MIN_PAGE_TWIPS`/`_MAX_PAGE_TWIPS` (1440/31680, "Word's own Page Setup
#: limits, 1in..22in a side") USED to sit above this and read as the backstop
#: underneath it. They were not one: the papers this preview has accept a
#: dimension only in [8361, 20190] (the smallest `_PAPERS` dimension minus the
#: tolerance, the largest plus it), which is strictly inside [1440, 31680], so
#: every pair the range test rejected the paper match rejected too and
#: deleting both lines outright left the whole suite green. The only way that
#: test could ever have changed an answer was by being TIGHTENED into the
#: papers' band -- i.e. by wrongly rejecting a real paper. Nothing is lost by
#: its removal and a false sense of a floor is not gained.
_PAPER_TOLERANCE_TWIPS = 30

#: 96dpi: 1440 twips to the inch, 96 px to the inch, so 15 twips to the pixel
#: exactly and the conversion is integral. The margin step is 24px.
_TWIPS_PER_PX = 15
_MARGIN_STEP_PX = _MARGIN_STEP_TWIPS // _TWIPS_PER_PX

#: The papers this preview has a sheet for, keyed by their name in
#: `office.css`. Written out as literals rather than derived, so the SET of
#: class names the fragment can emit is visible here and enumerable in a test.
#: Landscape is its own entry because Word swaps `w:w`/`w:h` itself for a
#: landscape page -- which is also why `w:orient` is deliberately not read:
#: the dimensions already ARE the orientation, and reading `orient` only
#: manufactures a file that contradicts itself with no correct resolution.
_PAPERS: dict[str, tuple[int, int]] = {
    "letter": (12240, 15840),
    "letter-land": (15840, 12240),
    "legal": (12240, 20160),
    "legal-land": (20160, 12240),
    "a4": (11906, 16838),
    "a4-land": (16838, 11906),
    "a5": (8391, 11906),
    "a5-land": (11906, 8391),
    "b5": (10318, 14570),
    "b5-land": (14570, 10318),
}

#: The text column a page must still have after its margins, in PIXELS,
#: because pixels are what reaches layout. **This is the bound that matters**:
#: each margin can be individually plausible while the pair is impossible, and
#: the pair is what a paginator DIVIDES by. A page whose content height is
#: zero or negative is a division by zero or a loop that never advances in any
#: "how many pages is this" computation. The paper it BITES on is a narrow
#: one: A5 is 559px wide and `_MAX_MARGIN_STEPS` (2in) a side leaves 175px,
#: each margin individually legal and the pair impossible -- which is the
#: fixture `_HOSTILE_PAGE_SETUPS` calls "the widest margins the stylesheet has,
#: on the smallest paper it has". This comment named `<w:pgMar w:left="6000"
#: w:right="6000"/>` on ordinary Letter for one round, and that example can
#: never reach here: 6000 twips is 16.7 quarter-inches, so `_margin_steps()`
#: refuses it two checks earlier, and on Letter the widest margins this
#: stylesheet HAS still leave 432px. Checked on the quantized values, since
#: those are the ones that reach the stylesheet.
_MIN_MEASURE_PX = 192

#: The two elements a `<w:sectPr>` is a SECTION inside of -- reading the
#: paragraph and not its `<w:pPr>`, which is the level the rule has to be
#: stated at. Everywhere else a `<w:sectPr>` is something else wearing the same
#: tag, and the cases that matter are real, not theoretical: `<w:sectPrChange>`
#: is what Word writes with Track Changes on and contains a whole `<w:sectPr>`
#: holding the setup the author REPLACED -- and `<w:pPrChange>`, the same
#: record one level up, contains a whole `<w:pPr>`. Offering every element
#: whose local name is `pPr` handed the revision copy to a legitimate owner
#: and the revoked setup won anyway, under the note "The page size is the
#: file's own". So the owner is the `<w:p>`, and `_Sections.offer()` hops
#: `p -> pPr -> sectPr` by direct child both times; `<w:pPrChange>` is not a
#: `<w:p>`'s `<w:pPr>` and nothing inside it can be reached that way.
_SECTION_OWNERS = frozenset({"body", "p"})

#: How many later sections are COMPARED against the first before this module
#: stops looking, and it is a bound in front of the work like every other one
#: here. The note it feeds used to fire on a COUNT -- `sections > 1` -- which
#: made it a claim the counter could not support: a continuous section break,
#: the ordinary way a `.docx` changes column count mid-page, copies the page
#: setup verbatim, so every such file was told "this file changes its page
#: setup part-way through" when nothing changed. Comparing is what justifies
#: that sentence, and comparing costs one `_page_setup()` per section, which
#: is a quantity the file chooses. Measured on the worst shape that fits under
#: `_MEMBER_BYTE_LIMIT` -- 28,000 sections, a **16,707-byte** attachment
#: holding 4,144,269 bytes of `word/document.xml`: 261.7 ms with this bound
#: against 340.8 ms without it, on a 256.1 ms floor that is the parse itself.
#: (The owner rule's own cost, one `find()` per `<w:pPr>` over all 28,000, is
#: the 5.6 ms between 256.1 and 261.7.) So: stop at the first difference, and
#: never make more than this many comparisons. Past the bound the weaker
#: sentence -- several sections, all laid out on the first one's paper -- is
#: still true, because "every page below uses the first one's setup" does not
#: depend on having looked.
_MAX_SECTIONS_COMPARED = 64

#: The outline is a SECOND COPY of every heading in the document, so it is a
#: quantity of payload the file controls and both halves of it need a ceiling.
#: Measured on a 400-heading fixture (`_MAX_BLOCKS` is the most headings that
#: can exist): unbounded it is +106,004 bytes on a 105,441-byte fragment in
#: Latin and +358,404 on 357,841 in Hangul -- it DOUBLES the response. Clipping
#: the text alone still leaves +52,514 / +112,734. Both together hold it to
#: +15,834 / +34,054, which are constants rather than multiples of the
#: document. 80 characters is already about three times what a reader sees:
#: an outline row is one CSS-ellipsised line in a 15rem column, which fits
#: roughly 28 Latin or 14 Hangul characters.
_MAX_OUTLINE_ROWS = 120
_MAX_OUTLINE_TEXT = 80

#: The two tokens that open a DTD, and how much of the previous chunk a scan
#: has to carry to see one that straddles a boundary.
_DTD_TOKENS = (b"<!doctype", b"<!entity")
_DTD_CARRY = max(len(token) for token in _DTD_TOKENS) - 1

#: The byte signatures expat auto-detects as an encoding that is NOT
#: ASCII-compatible (XML 1.0 Appendix F): the UTF-16/UTF-32 BOMs, the BOM-less
#: shapes it recognises from the first bytes of the document's opening `<`, and
#: EBCDIC. Every one of them makes an ASCII byte scan blind, which is exactly
#: how a UTF-16 `<!DOCTYPE` used to reach expat.
#:
#: **The UTF-16 entries are two bytes, not four, and that asymmetry was a hole.**
#: This table used to spell the BOM-less UTF-16 shapes as `<?` -- `b"\x00<\x00?"`
#: / `b"<\x00?\x00"` -- i.e. only a document that opens with an XML DECLARATION,
#: which is optional in a well-formed document. Expat auto-detects UTF-16 from
#: the `<`+NUL / NUL+`<` pair alone, so a part that is BOM-less UTF-16 and opens
#: straight into `<!DOCTYPE` matched nothing here, carried no ASCII
#: `encoding=` line, and spelled its DTD tokens in bytes `_DTD_TOKENS` cannot
#: see -- guard #2 defeated end to end, and the entities expanded (measured on
#: this branch: `<!DOCTYPE d [<!ENTITY a "AAAA">]><d>&a;&a;</d>` encoded
#: UTF-16LE parsed and expanded). A NUL as the first or second byte is not
#: something a UTF-8 XML part can start with, so the two-byte prefixes refuse
#: the whole family rather than the one spelling of it.
#:
#: **Two rows can no longer be the row that decides, and saying which is the
#: point of listing them.** `bytes.startswith(tuple)` matches on any member, so
#: `b"\xff\xfe\x00\x00"` (UTF-32LE BOM) is already covered by `b"\xff\xfe"` and
#: `b"<\x00\x00\x00"` (BOM-less UTF-32LE) by the `b"<\x00"` this table grew
#: when the four-byte UTF-16 prefixes were shortened to two. This line used to
#: say "the UTF-32 entries stay because their NUL pair sits where the UTF-16
#: ones do not", which is true of the two BIG-endian rows and false of those
#: two. They stay as the enumeration of the family -- shorten or drop a
#: two-byte prefix and they are load-bearing again.
#:
#: **What keeps this paragraph from rotting is `tests/test_office_preview.py`'s
#: `_ENCODING_SIGNATURES`, not a test that reads this tuple.** This line named
#: `test_the_encoding_refusal_names_every_row_it_can_still_decide` for that
#: job, and its coverage half was `for signature in _NON_UTF8_SIGNATURES:` --
#: a loop over the constant it was pinning, so a DELETED row was not tested at
#: all and five of the nine could be removed with the full suite green. The
#: enumerated copy lives in the test file and is one parametrized case per
#: row; the surviving assertion here is only that the two agree.
_NON_UTF8_SIGNATURES = (
    b"\x00\x00\xfe\xff",
    b"\xff\xfe\x00\x00",
    b"\xfe\xff",
    b"\xff\xfe",
    b"\x00\x00\x00<",
    b"<\x00\x00\x00",
    b"\x00<",
    b"<\x00",
    b"\x4c\x6f\xa7\x94",
)

#: `encoding="..."` out of an XML declaration, matched on the raw bytes of the
#: first line. Only the UTF-8 spellings are accepted; see `_refuse_non_utf8`.
_XML_DECL_ENCODING_RE = re.compile(rb"""^<\?xml[^>]{0,200}?encoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")
_UTF8_ENCODING_NAMES = frozenset({"utf-8", "utf8", "us-ascii", "ascii"})


class OfficePreviewError(Exception):
    """This attachment cannot be previewed, and the reason is reader-facing.

    Deliberately ONE exception type for every failure -- a corrupt zip, a
    missing part, a `.docx` that is really a `.txt`, a refused DTD, a part
    larger than the byte limit. The route turns it into a panel that says so
    with the download button beside it, so the distinction that matters to a
    reader is "preview or not", not which of eleven internal errors fired.

    The message is shown to the reader, so it says what happened in ordinary
    words and never includes a filesystem path -- the same rule the storage
    layer's own errors follow (see the commit that stopped a 500 from handing
    out the server's filesystem layout).
    """


@dataclass(frozen=True)
class Cell:
    """One spreadsheet cell, or one Word table cell.

    `numeric` drives right-alignment in the macro and nothing else; it is the
    cell's own type, not a guess from the rendered text, so a *text* cell
    holding "42" stays left-aligned exactly as it does in Excel.
    """

    text: str
    colspan: int = 1
    rowspan: int = 1
    bold: bool = False
    numeric: bool = False


@dataclass(frozen=True)
class Row:
    """One rendered spreadsheet row, carrying the number the FILE gave it.

    `number` is 1-based and comes from `<row r="...">`, not from the row's
    position in this list, because a worksheet's rows are SPARSE: the vault's
    own `2026-집행원장.xlsx` declares `<row r="1">` and then `<row r="3">`, so
    322 row elements end at row 323. A gutter numbered from the loop index
    would be off by one from the second row down and would name a cell `B200`
    that the file calls `B201` -- an address a reader takes back to Excel and
    finds the wrong value in. The numbers were always here; `_apply_merges()`
    simply used to throw them away on the way out.

    `padding` is how many empty grid columns to emit after the row's own
    cells so the sheet has a straight right edge. Computed here rather than in
    the template because a `rowspan` reaching down from an earlier row
    occupies a column in this one WITHOUT putting a `<td>` in it, so
    `sum(colspan)` is not the row's width and a template that subtracted it
    from the sheet width would pad a merged row too far and shear the grid.
    """

    number: int
    cells: list[Cell] = field(default_factory=list)
    padding: int = 0


@dataclass(frozen=True)
class Sheet:
    #: `truncated`: a row arrived that this reader would not render. It is set
    #: by the arrival of that row, not by `len(rows) >= _MAX_ROWS`, and the
    #: difference is a note that lies -- the same off-by-one the `wide` flag
    #: was split out to fix, which was still live on the row side: a sheet of
    #: exactly `_MAX_ROWS` rows, every one of them shown, was told it was
    #: longer than `_MAX_ROWS`.
    #: `capped`: a READ limit stopped the read -- `_MEMBER_BYTE_LIMIT` on the
    #: bytes, or `_MAX_LIVE_ELEMENTS` on the tree those bytes became (see
    #: `_stream_sheet()`'s assignment). This line named only the 4 MiB byte
    #: limit for a round after the element cap was folded into the same flag,
    #: which made it false for the cause that fires FIRST and far earlier: a
    #: worksheet part of 1,200,174 bytes -- 29% of `_MEMBER_BYTE_LIMIT` --
    #: comes back capped, and raising the byte limit to read it would do
    #: nothing at all. Reported separately from `truncated` and worded as
    #: "reading stopped" rather than "the sheet is longer", because a read
    #: that stopped genuinely cannot tell whether anything was left.
    #: `wide`: some row had a cell past `_MAX_COLUMNS` that was not rendered.
    #: All three are facts about what this reader REFUSED, reported by the code
    #: that refused it -- none is recoverable afterwards from the rows that
    #: survived.
    #: `columns`: how many grid columns the widest row occupies, which is what
    #: the A/B/C header row is built from. Not `max(len(row))`: after
    #: `_apply_merges()` a merged row holds fewer cells than it is wide.
    name: str
    rows: list[Row] = field(default_factory=list)
    columns: int = 0
    truncated: bool = False
    capped: bool = False
    wide: bool = False
    #: `hidden_parts`: this sheet holds a `<row hidden="1">` or a
    #: `<col hidden="1">` and DRAWS it. Not a fourth refusal like the three
    #: above -- nothing here refuses a hidden row -- but the same obligation:
    #: what is on screen differs from what Excel shows, and the one note that
    #: comes closest ("a gap in the numbers is a row the file left empty")
    #: teaches a reader that consecutive numbering means nothing was left out.
    #: `_read_spreadsheet()` turns it into the workbook-wide sentence.
    hidden_parts: bool = False
    #: `drawing`: this sheet carries a `<drawing r:id>` -- a chart, a picture
    #: or a shape. Nothing here draws one; it exists so `_read_spreadsheet()`
    #: can tell a sheet that is EMPTY from one whose whole content is a
    #: drawing, which the macro would otherwise call "This sheet is empty."
    drawing: bool = False


@dataclass(frozen=True)
class Run:
    """A stretch of Word text with uniform emphasis.

    Only bold and italic survive. Everything else Word can put on a run
    (colour, size, face, highlighting) is dropped and said so in `notes` --
    carrying it would mean emitting style attributes built from file content,
    which is the one thing this module exists not to do.
    """

    text: str
    bold: bool = False
    italic: bool = False


@dataclass(frozen=True)
class Item:
    """One `<li>` of a Word list, with the items nested under it.

    A tree, because real `<ul>`/`<li>` nesting is the only shape that gives a
    screen reader the depth a sighted reader gets from the indent -- and
    because a `<div class="office-li">` per item, which is what this rendered
    before, is not a list at all.

    Built by `_list_tree()` AFTER `_MAX_BLOCKS` has been applied. The order
    matters: see `_group_lists()`.
    """

    runs: list[Run] = field(default_factory=list)
    ordered: bool = False
    children: list[Item] = field(default_factory=list)


@dataclass(frozen=True)
class Block:
    """One top-level piece of a Word document.

    `kind` is one of `title`, `subtitle`, `heading`, `paragraph`, `quote`,
    `list`, `table`. `list-item` exists too, but only INSIDE the walker: it is
    what a paragraph carrying `<w:numPr>` or a `List*` style becomes, and
    `_group_lists()` folds a consecutive run of them into one `list` block
    before a template ever sees it.

    `level` is a heading's 1..6 or a list item's 0..`_MAX_LIST_DEPTH`,
    depending on `kind`; both are bounded where they are read.

    `anchor` is the heading's id number, and it is minted HERE rather than in
    the macro so the heading's `id` and the outline row's `href` have one
    source of truth instead of agreeing by both happening to iterate the same
    list. It is an `int` this server counted, bounded by `_MAX_BLOCKS`:
    nothing about it comes from the file, so it needs no slug, no dedup and no
    collision rule against `render.slugify_heading()`.
    """

    kind: str
    runs: list[Run] = field(default_factory=list)
    rows: list[list[Cell]] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)
    level: int = 0
    ordered: bool = False
    anchor: int = 0


@dataclass(frozen=True)
class OutlineEntry:
    """One row of the document outline: a heading, projected.

    A projection of blocks already parsed, not a new read -- so it cannot
    outlive `_MAX_BLOCKS`. What it CAN outgrow is the response, because it is
    a second copy of every heading's text; `_MAX_OUTLINE_ROWS`/
    `_MAX_OUTLINE_TEXT` are that bound, and they are spent in characters,
    which is the unit the fragment emits.
    """

    text: str
    level: int
    anchor: int


@dataclass(frozen=True)
class PageSetup:
    """The file's own page geometry, quantized to paper this preview has.

    Three fields and not six: `paper` is one of `_PAPERS`' keys and the two
    margins are quarter-inch counts. That is the whole point -- the file's
    numbers decide WHICH of a closed set of sheets the reader gets, they never
    become the sheet's dimensions. `css_class` is the only thing that leaves
    this module, and it is a literal plus two small integers.

    **The bound is structural, not a check somewhere upstream.** `__post_init__`
    refuses anything else, so a `PageSetup` cannot exist holding a value the
    stylesheet has no rule for -- which is what makes the class name safe by
    construction rather than by `_page_setup()` having been written correctly.
    """

    paper: str
    margin_v: int
    margin_h: int

    def __post_init__(self) -> None:
        if self.paper not in _PAPERS:
            raise ValueError(f"no paper named {self.paper!r}")
        for steps in (self.margin_v, self.margin_h):
            if not isinstance(steps, int) or not (_MIN_MARGIN_STEPS <= steps <= _MAX_MARGIN_STEPS):
                raise ValueError(f"margin {steps!r} is not a quarter-inch count this preview has a rule for")

    @property
    def css_class(self) -> str:
        return f"office-pg-{self.paper} office-pmv-{self.margin_v} office-pmh-{self.margin_h}"


@dataclass(frozen=True)
class Preview:
    """What the modal shows: a kind, the content, and the honest caveats.

    `notes` is not decoration. A preview that quietly drops a sheet's images,
    its colours and its currency symbols, and then shows a reader `0.4237`
    where Excel shows `42.4%`, teaches them the wiki is lying to them. Saying
    what is missing is the same policy `.wiki-embed-missing` states for a
    missing embed, applied to a partial one.
    """

    kind: str
    sheets: list[Sheet] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)
    outline: list[OutlineEntry] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: The class list the paper carries, or `""` for this preview's own sheet.
    page_class: str = ""
    #: Notes that are true only where NO page boundary is drawn, and notes that
    #: are true only where one IS. They are separate lists because the boundary
    #: is drawn by `office_preview.js` and the fragment is served before that
    #: script has run -- or without it ever running. The un-scripted state is
    #: the complete one (`flat_notes` ship visible, `paged_notes` ship
    #: `hidden`), the same rule `office_sheets` follows with its panes, and the
    #: script swaps them only once it has actually laid the pages out. A note
    #: about "this preview's pages" served next to a document that has none is
    #: the same invented fact as a page boundary the file cannot support.
    flat_notes: list[str] = field(default_factory=list)
    paged_notes: list[str] = field(default_factory=list)
    #: Notes that are true only where the paper is drawn AT THE SIZE THIS
    #: MODULE CHOSE FOR IT, and the ones that are true where the window has
    #: overruled it. A third pair for a third thing the server cannot know:
    #: "The page size is the file's own" is a claim about what is on screen,
    #: and on a phone `office.css`'s `--page-squeeze` overrides both the width
    #: and the margins, so the sentence was measurably false there while
    #: shipping unconditionally. It is not a scripted/un-scripted split -- a
    #: dead script must still get the right one of the two -- so unlike
    #: `flat_notes`/`paged_notes` these are swapped by MEDIA QUERIES in
    #: `office.css`: ONE PER SQUEEZE, each at the same query as the squeeze it
    #: is about (40rem for the nine papers wider than it, 34.9375rem for A5,
    #: which is narrower than that breakpoint and squeezed by its own rule),
    #: and each scoped OUT of the paged state, where `.office-sheet` never
    #: reads `--page-squeeze` and the sheets stay the file's own paper at any
    #: window width. This comment said "the same breakpoint" while there was
    #: one.
    paper_notes: list[str] = field(default_factory=list)
    squeezed_notes: list[str] = field(default_factory=list)


# -- zip + XML plumbing --------------------------------------------------------


def _read_capped(archive: zipfile.ZipFile, name: str, limit: int) -> tuple[bytes, bool]:
    """Decompresses at most `limit` bytes of one part.

    `ZipFile.open()` + a bounded `read()` rather than `ZipFile.read()`:
    `read()` materializes whatever the member decompresses to, which for a
    bomb is gigabytes. A bounded read decompresses lazily and stops, so the
    ratio between the stored and the real size stops being interesting.

    Returns `(data, truncated)`. A truncated part is still worth parsing --
    `_XmlPart` is a pull parser, which yields every element that
    closed before the cut and simply never sees the rest -- so the caller gets
    the first N rows of a huge sheet instead of an error.

    `limit` is REQUIRED and every caller passes `_INDEX_BYTE_LIMIT`: the only
    parts read this way are the workbook's index parts, which no display
    budget reaches at all (see `_INDEX_BYTE_LIMIT`); the sheet and document
    walkers stream and stop early instead. It carried a
    `_MEMBER_BYTE_LIMIT` default and a docstring describing a caller that
    takes it, which is how a fourth part would have quietly got an 8x looser
    bound than the three that exist.
    """
    try:
        with archive.open(name) as handle:
            data = handle.read(limit + 1)
    except KeyError as exc:
        raise OfficePreviewError("This file is missing a part that every file of its type has.") from exc
    except _MEMBER_READ_ERRORS as exc:
        # `BadZipFile` covers a forged size or a bad CRC (measured: forging a
        # member's uncompressed size DOWN buys "Bad CRC-32", not a larger
        # read); see `_MEMBER_READ_ERRORS` for the rest.
        raise OfficePreviewError("This file could not be read -- it may be corrupt or password-protected.") from exc
    if len(data) > limit:
        return data[:limit], True
    return data, False


def _refuse_non_utf8(data: bytes) -> None:
    """Refuses a part in any encoding but UTF-8, before a byte of it is parsed.

    This is the guard the DTD scan below RESTS ON, and for a while it was not
    here. Expat auto-detects the encoding of a part from its first bytes, so a
    `word/document.xml` written as a UTF-16 byte-order mark followed by
    `xml.encode("utf-16-le")` parses perfectly while containing not one of the
    ASCII bytes a scan for `<!doctype` looks for -- measured on this branch: a
    UTF-16 part carrying `<!ENTITY hi "...">` was accepted and its entity
    expanded into the preview, while the identical payload in UTF-8 was
    refused. A scan over raw bytes is a guard only over bytes it can read.

    Refusing outright rather than decoding-then-scanning, and that is the
    smaller honest guard rather than the lazier one: OOXML in the wild is
    UTF-8 (the ECMA-376 packages Excel, Word, LibreOffice, openpyxl and
    python-docx write all declare it), a refusal degrades into the same
    "cannot preview, download still works" panel as any other unreadable
    file, and normalising instead would mean this module deciding what a
    hostile part's encoding *really* is and being right about it in the same
    way expat is -- a second decoder to keep in agreement with the first, to
    support files nothing produces.
    """
    prologue = data[:256]
    if prologue.startswith(_NON_UTF8_SIGNATURES):
        raise OfficePreviewError("This file stores its contents in a text encoding that files of this type never use.")
    declared = _XML_DECL_ENCODING_RE.match(prologue)
    if declared is not None and declared.group(1).decode("ascii", "replace").lower() not in _UTF8_ENCODING_NAMES:
        raise OfficePreviewError("This file stores its contents in a text encoding that files of this type never use.")


class _XmlPart:
    """A pull parser for one XML part, with the DTD refusal in front of it.

    A PULL parser, not `fromstring()`/`iterparse()`, for one reason: the data
    may have been cut mid-element by `_read_capped()`. `fromstring()` on a
    truncated part raises and yields nothing; a pull parser hands back every
    element that closed before the cut and is simply never asked to `close()`.
    That is what makes "the first 200 rows of a 30,000-row sheet" a preview
    rather than an error.

    **The DTD refusal.** A DTD is the door every XML attack in this threat
    model walks through: an external entity reading a file off the server, a
    billion-laughs expansion, a parameter-entity fetch. OOXML has no DTD --
    not "usually", ever; the format is schema-defined -- so a byte scan for
    the two tokens that open one costs a `bytes.find` per chunk and closes all
    three before expat sees them.

    A scan rather than an expat handler, and that IS the second choice: the
    right answer would be `StartDoctypeDeclHandler`, but CPython's C
    `XMLParser` exposes no `parser` attribute to hang it on (verified on
    3.13) and `ElementTree` removed its own `doctype()` hook in 3.9, so there
    is no supported way to install one. The scan is coarser -- a `<!DOCTYPE`
    inside a CDATA section would be refused too -- and that failure direction
    is a file refusing to preview ITSELF, which is the harmless one.

    **A scan is a guard only if it sees the token.** This is a class, and not
    the pair of free functions it replaces, because a scan over independent
    chunks has two blind spots and neither is visible from inside one chunk:

    * the part's ENCODING, which only its first bytes decide (`_refuse_non_utf8`,
      called once here on the first bytes fed -- the reason the "have I
      started" flag is state and not an argument), and
    * a token STRADDLING a chunk boundary. `_read_sheet()`/`_document_blocks()`
      feed 64 KiB at a time, and a `<!DOCTYPE` placed across offset 65536 with
      its `<!ENTITY` across 131072 was accepted and expanded (measured). The
      carry below is the previous chunk's last `_DTD_CARRY` bytes, which is
      one byte short of the longest token -- enough that no split can hide one.

    Measured, for why this is not left to libexpat's own amplification limit:
    the limit does fire, but a 37,895-byte billion-laughs `.docx` peaked at
    197.2 MB of RSS before it did, in the one process that serves the whole
    wiki (AGENTS.md's "one worker, one process, per `WIKI_ROOT`").

    **Depth is state too, and it is the one quantity an END-event reader
    cannot see.** End events arrive innermost-first, so nothing at all is
    reported until the deepest element of an opening chain closes: a
    `word/document.xml` of 90,000 `<w:tbl><w:tr><w:tc>` levels drained EIGHT
    THOUSAND elements and peaked at 72,283,740 bytes (measured, from a
    9,458-byte attachment), because every cap its caller has is tested against
    what has closed. `track_depth=True` asks the parser for start events as
    well and counts them, so `max_depth` is known while the chain is still
    open and a caller can stop feeding on it -- the bound in front of the work
    rather than after it. Off by default: it doubles the event volume, and the
    sheet walkers have no depth to bound.
    """

    def __init__(self, *, track_depth: bool = False) -> None:
        self._parser: ET.XMLPullParser[ET.Element] = ET.XMLPullParser(("start", "end") if track_depth else ("end",))
        self._carry = b""
        self._started = False
        self._track_depth = track_depth
        #: How deep the parser has been at its deepest. Meaningful only with
        #: `track_depth`; `0` otherwise, since no start event is ever seen.
        self.max_depth = 0
        #: The elements currently open, outermost first. Only start events can
        #: build it, so it is empty without `track_depth` -- and `drain_pairs()`
        #: then reports every parent as `None`, which is what a caller that did
        #: not ask for them expects.
        self._open: list[ET.Element] = []

    def feed(self, data: bytes) -> None:
        if not data:
            return
        if not self._started:
            self._started = True
            _refuse_non_utf8(data)
        scanned = (self._carry + data).lower()
        if any(token in scanned for token in _DTD_TOKENS):
            raise OfficePreviewError("This file declares a document type, which files of this type never do.")
        self._carry = data[-_DTD_CARRY:]
        try:
            self._parser.feed(data)
        except ET.ParseError as exc:
            raise OfficePreviewError("This file's contents could not be read -- it may be corrupt.") from exc

    def open_elements(self) -> list[ET.Element]:
        """The elements still open, outermost first. Empty without `track_depth`."""
        return list(self._open)

    def drain(self) -> list[ET.Element]:
        """Every element that has closed since the last call."""
        return [element for element, _parent in self.drain_pairs()]

    def drain_pairs(self) -> list[tuple[ET.Element, ET.Element | None]]:
        """The same, each paired with the element it closed INSIDE.

        The parent is what an end-event reader otherwise cannot have --
        `ElementTree` keeps no upward link -- and it is what lets a caller free
        a child its caps have already refused. `None` without `track_depth`.
        """
        closed: list[tuple[ET.Element, ET.Element | None]] = []
        try:
            # Only "start" and "end" are asked for, and both carry an element.
            for event, element in cast("Iterator[tuple[str, ET.Element]]", self._parser.read_events()):
                if event == "start":
                    self._open.append(element)
                    self.max_depth = max(self.max_depth, len(self._open))
                    continue
                if self._open:
                    self._open.pop()
                closed.append((element, self._open[-1] if self._open else None))
        except ET.ParseError as exc:
            raise OfficePreviewError("This file's contents could not be read -- it may be corrupt.") from exc
        return closed


def _elements(data: bytes) -> tuple[list[ET.Element], bool]:
    """Every element that closed in one part, and whether the parse was stopped.

    Fed in `_INDEX_CHUNK_BYTES` slices rather than whole, so `_MAX_INDEX_ELEMENTS`
    is the bound IN FRONT of the work: `part.feed(data)` in one call builds
    the entire tree before anything can look at it, which is the shape that
    let 512 KiB of junk cost 28 MB out of a 1,868-byte attachment. The three
    callers are the workbook index parts; `_read_capped()` has already held
    `data` to `_INDEX_BYTE_LIMIT`, so this is the second unit and not a
    replacement for the first.

    The count is `closed + still open`. Draining alone cannot see an opening
    chain -- 85,000 nested `<a>` drain nothing at all until the innermost one
    closes -- which is exactly why `_XmlPart` grew `track_depth` for the
    document walker.
    """
    part = _XmlPart(track_depth=True)
    closed: list[ET.Element] = []
    for start in range(0, len(data), _INDEX_CHUNK_BYTES):
        part.feed(data[start : start + _INDEX_CHUNK_BYTES])
        closed.extend(part.drain())
        if len(closed) + len(part.open_elements()) > _MAX_INDEX_ELEMENTS:
            return closed, True
    return closed, False


def _next_chunk(handle) -> bytes:
    """One decompressed chunk, or `b""` at the end of the member.

    The read is guarded and the guard is not decoration: `zlib.error` is not
    an `OSError`, so a member whose deflate stream is corrupt (an interrupted
    sync is enough) raised straight out of the streaming walkers -- past every
    handler in this module -- and 500ed a route whose whole contract is that
    an unreadable file still answers 200 with a download button.
    """
    try:
        return handle.read(_CHUNK_BYTES)
    except _MEMBER_READ_ERRORS as exc:
        raise OfficePreviewError("This file could not be read -- it may be corrupt or password-protected.") from exc


def _local(element: ET.Element, namespace: str) -> str:
    """The tag's local name, or `""` if it is not in `namespace`.

    Namespace-checked rather than string-suffixed: `w:p` and some other
    vocabulary's `p` are different elements, and a Word document embeds
    several other vocabularies (drawing, math, VML) whose tag names collide.
    """
    tag = element.tag
    return tag[len(namespace) :] if isinstance(tag, str) and tag.startswith(namespace) else ""


def _is_true(value: str | None) -> bool:
    """An ECMA-376 `ST_OnOff` attribute, in every spelling the schema has.

    `hidden="1"`, `hidden="true"` and `hidden="TRUE"` are the same attribute
    and Excel writes the first; a reader that tested `== "1"` would be right
    about Excel and wrong about everything else that writes these files.
    `"on"`/`"off"` are the third pair: `ST_OnOff` is a union of `xsd:boolean`
    with them, and Word writes `w:val="off"` for a toggle it switches off. Only
    `"off"` was ever read correctly here by accident -- anything unrecognised
    answers `False` -- so `"on"` is the spelling this list was missing, and it
    became load-bearing when `_toggle_on()` started reading `w:val` through
    this function rather than testing for the element's presence.
    """
    return (value or "").strip().lower() in ("1", "true", "on")


def _toggle_on(element: ET.Element | None, attribute: str) -> bool:
    """An ECMA-376 `CT_OnOff` TOGGLE: present, and not switched off.

    Presence is not the value. `<w:b/>` and `<w:b w:val="1"/>` are bold on;
    `<w:b w:val="0"/>` and `<w:b w:val="false"/>` are bold OFF, and that
    spelling is not exotic -- it is the only way a run turns bold off against
    a style that carries it, which is what Word writes when an author
    un-bolds one clause of a heading or one cell of a bold table header, and
    what `python-docx` writes for `run.bold = False`. Read as presence, the
    preview emitted `<strong>` for exactly the runs the file says are NOT
    bold: the file's own emphasis map, negated, and announced to a screen
    reader as emphasis too.

    The default for an absent attribute is TRUE, which is the half that makes
    this a toggle rather than a boolean and the reason `_is_true()` cannot be
    called on its own here. `attribute` is the fully-qualified name because
    the two vocabularies disagree: WordprocessingML writes `w:val` and
    SpreadsheetML's `<font><b val="0"/>` writes a bare `val`.
    """
    if element is None:
        return False
    value = element.get(attribute)
    return value is None or _is_true(value)


#: The cell a padded column stands in for. Shared because `Cell` is frozen
#: and every one of these is identical.
_BLANK = Cell(text="")


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + "…"


def _take(pieces: Iterable[str], limit: int, separator: str = "") -> str:
    """The first `limit`-ish characters of `pieces` -- and nothing after them
    is ever asked for.

    **The bound goes in FRONT of the work, which is the half `_clip()` cannot
    do.** `_clip()` is a bound on the RESULT: by the time it runs, the whole
    string has been built, so `"".join(...)` over a heading's 1,900 runs pays
    3.8M characters to produce the 80 this module keeps. That is the same bug
    class this module has now had eight rounds of -- *a quantity the file
    declares is trusted, or the budget's unit is not the output's unit* -- in
    its third shape: **the bound is spent in the output's unit and the cost is
    paid in the input's**. Measured on a 22 KB `.docx` holding one heading of
    1,900 runs x 2,000 characters: `office.preview()` was 0.333 s and a
    **58.1 MB** allocation peak, of which `_outline()` alone was 0.307 s and
    54.0 MB, to emit one 81-character row. Feeding the same runs through here
    is 0.031 s and 5.2 MB for the byte-identical row.

    `pieces` is an ITERABLE and is meant to be lazy: the caller's generator is
    abandoned mid-way, so the work it would have done is never done either.
    The overshoot is one piece, which every caller keeps bounded by `_MAX_TEXT`
    (a `Run.text` is clipped where it is built) -- so what comes back is at
    most `limit + _MAX_TEXT` characters and the caller still clips the result
    to whatever it actually shows.
    """
    taken: list[str] = []
    size = 0
    for piece in pieces:
        taken.append(piece)
        size += len(piece) + len(separator)
        if size > limit:
            break
    return separator.join(taken)


@dataclass
class _Budget:
    """How many of something the whole file may still emit. One counter.

    A class and not an `int` because it is shared and MUTATED across a walk --
    the same reason `_TextBudget` is one -- and a per-table copy is exactly the
    mistake `_MAX_CELLS`' comment records for `_MAX_SHEETS`.

    `overflowed` is set only where something was actually REFUSED, never at
    the moment the count reaches zero: a document whose last table cell spends
    the last of the budget was shown whole, and a note saying otherwise is the
    off-by-one `Sheet.truncated`/`_document_blocks()` have each been split to
    avoid.
    """

    left: int
    overflowed: bool = False
    #: The three per-TABLE refusals, which `overflowed` cannot carry because
    #: they are not about this budget: `_MAX_TABLE_ROWS` cuts a table's rows,
    #: `_MAX_COLUMNS` cuts a row's cells, and `_MAX_TABLE_DEPTH` stops
    #: `_cell_pieces()` descending into a table nested in a cell. All three
    #: `break`/`continue`d in silence for several rounds, which made them the
    #: only truncations left in this module with no sentence -- measured, a
    #: 150-row table showed 100 rows and a 60-column one showed 40 under the
    #: unchanged four-sentence baseline, and eight levels of nesting lost four
    #: of the file's nine text tokens. The module docstring states the policy
    #: three times ("the gaps are *said out loud* in `Preview.notes`") and the
    #: spreadsheet half has carried `Sheet.truncated`/`Sheet.wide` for the same
    #: cuts since it was written.
    rows_cut: bool = False
    columns_cut: bool = False
    depth_cut: bool = False
    #: `id(<w:tbl>) -> how many of its `<w:tr>` have closed`. State, because
    #: the tree cannot answer it: `feed()` parses a whole 64 KiB chunk before
    #: anything is drained, so a `<w:tbl>` already holds rows this walk has not
    #: reached and neither `len(table)` nor `table[-1] is row` says which row
    #: just closed. It is what lets `_trim_row()` free the rows past
    #: `_MAX_TABLE_ROWS` as they arrive, the way it already frees the cells
    #: past `_MAX_COLUMNS`.
    rows_seen: dict[int, int] = field(default_factory=dict)


@dataclass
class _TextBudget:
    """How many characters of cell text the whole workbook may still emit.

    A budget in the unit the FRAGMENT emits, and the one the grid was missing:
    `_MAX_CELLS` is the grid's AREA and `_MAX_TEXT` is one cell, and their
    product is the 48 MB `_MAX_GRID_TEXT` exists to pin. Mutable and shared
    across every sheet, because a per-sheet copy multiplies by `_MAX_SHEETS`,
    which is exactly the mistake `_MAX_CELLS`' own comment records.

    A cell past the budget is CUT and marked with the same ellipsis `_clip()`
    uses, never silently emptied: a truncation a reader cannot see is the
    failure this module's notes policy exists to refuse, and `exhausted` is
    what `_read_spreadsheet()`/`_read_document()` say out loud.

    **A cut cell SPENDS the budget it was cut against**, and for one round it
    did not: `take()` decremented `left` only on the branch that fits, so once
    the remainder was smaller than a cell's text every remaining cell was
    handed that same remainder again and the total emitted was `cells x
    remainder` rather than `_MAX_GRID_TEXT`. It was invisible because the
    hostile fixture happens to divide exactly -- 200,000 % 2,000 == 0, so
    `left` landed on 0 by luck. At a string length of 1,961 the identical
    48,907-byte attachment rendered a **46,813,046-character** fragment with a
    378 MB allocation peak, 24x the ceiling clause (5) asserts, reopening the
    whole of what this budget was added to close. That is the module's own bug
    class one more time: the budget's spender was charged nothing for the
    output it emitted.
    """

    left: int
    exhausted: bool = False

    def take(self, text: str) -> str:
        if not text:
            return text
        if len(text) > self.left:
            kept = text[: max(0, self.left)]
            self.left = 0
            self.exhausted = True
            return kept + "…"
        self.left -= len(text)
        return text

    def spend(self, count: int) -> None:
        """Charges `count` characters a caller has already bounded itself.

        The document half takes its allowance up front (`min()` against
        `_MAX_PARAGRAPH_TEXT`/`_MAX_TEXT`) so the characters past the budget
        are never built at all, then says here what it used. `exhausted` is
        the caller's to set, because reaching exactly zero is not a cut and a
        note that says text was dropped when none was is the failure this
        budget's own policy refuses.
        """
        self.left = max(0, self.left - count)

    def refund(self, count: int) -> None:
        """Gives back what a block that will never be emitted was charged.

        **The document half charges some text TWICE, and this is the half that
        gives one of them back.** Every `<w:p>` closes, so every `<w:p>` inside
        a `<w:tc>` is passed to `_paragraph_block()` and charged here -- and
        `_close_element()`'s `<w:tc>` arm then throws that block away, because
        `_table_block()` re-reads the same characters off the tree through
        `_cell_pieces()` and charges them again. So for a table the budget's
        unit was not the fragment's: measured, a 969-byte `.docx` of 110
        one-cell rows holding 209,000 characters emitted **100**, while the
        identical 209,000 characters as plain paragraphs emitted 201,404, and
        at 57% of the budget the "more text than a preview shows" note was
        already on screen. `<mc:Fallback>` is the same shape -- a second copy
        of what `<mc:Choice>` already contributed, dropped and refunded.

        Exact rather than approximate: the caller records what the budget
        actually moved while it built the block, so a refund can only ever
        return characters this walk will not emit.
        """
        self.left += count


def _no_content_error(archive: zipfile.ZipFile, prefix: str, sentence: str) -> OfficePreviewError:
    """The "nothing readable in here" refusal, with the media count folded in.

    An image-only `.docx` -- a scan, which is an entirely ordinary thing to
    find in a vault -- has nothing this module can read and exactly one thing
    a reader wants to know. Answering "No readable text could be found in this
    document." and stopping there says the file is empty, which is false, and
    `_media_note()` already holds the true half; it was simply on the success
    path, which this file never reaches.
    """
    media = _media_note(archive, prefix)
    return OfficePreviewError(f"{sentence} {media}" if media else sentence)


def _media_note(archive: zipfile.ZipFile, prefix: str) -> str | None:
    """ "3 embedded images are not shown", or `None` when there are none.

    Counted from the zip's own member list rather than from the drawing
    relationships, because it needs to be true rather than precise: the point
    is that a reader who can see the file in Excel and cannot see a picture
    here is told why. Doing it the precise way (resolving each anchor) is what
    forces a 13 MB `Pillow` dependency in the library route, for an answer no
    better than this one.
    """
    count = sum(1 for name in archive.namelist() if name.startswith(prefix) and not name.endswith("/"))
    if not count:
        return None
    return f"{count} embedded image{'s are' if count != 1 else ' is'} not shown."


# -- spreadsheets --------------------------------------------------------------


def _column_index(ref: str | None, previous: int) -> int:
    """`"AB12"` -> 27 (0-based). Falls back to `previous + 1`.

    The fallback is not defensive padding: `r` on `<c>` is optional in
    ECMA-376 and real exporters omit it, in which case position IS the
    column.
    """
    match = _CELL_REF_RE.match(ref or "")
    if match is None:
        return previous + 1
    index = 0
    for character in match.group(1).upper():
        index = index * 26 + (ord(character) - 64)
    return index - 1


def _declared_count(raw: str | None, default: int) -> int:
    """A count the FILE declares -> an `int`, or `default`. See `_COUNT_RE`.

    The one place the "a regex FIRST, then use it" rule is spelled, so the
    four call sites that used a bare `int()` cannot drift apart from the five
    that already had a pattern in front of them (`_CELL_REF_RE`,
    `_ROW_REF_RE`, `_HEADING_STYLE_RE`, `_LIST_LEVEL_RE`, `_TWIPS_RE`).
    """
    return int(raw) if raw is not None and _COUNT_RE.match(raw) else default


#: The column-letter alphabet. A constant, and the header row's ONLY source.
_COLUMN_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def column_label(index: int) -> str:
    """`0` -> `"A"`, `26` -> `"AA"`. The text of one gutter column header.

    Public because a template filter calls it (`templating.column_letter`),
    and the inverse of `_column_index()` above. It is generated from a fixed
    alphabet over an `int`, never copied out of the file -- which is what
    keeps the claim in `office_preview.html` true after the gutter landed:
    not one character of the header row is attacker-influenced, so the grid
    adds no new place file content could reach an attribute or a tag name.
    """
    if index < 0:
        return ""
    label = ""
    while True:
        label = _COLUMN_ALPHABET[index % 26] + label
        index = index // 26 - 1
        if index < 0:
            return label


def _format_kinds(data: bytes) -> tuple[dict[int, str], set[int], bool]:
    """Reads `xl/styles.xml` into `(style index -> the format's kind, bold style indexes)`.

    The kind is one of `date`, `time`, `duration` and `percent` -- the four
    format families a reader would otherwise be *misled* by. `duration` is its
    own kind and not a `time`, because an elapsed format's hours run past 24
    and a clock's do not: see `_ELAPSED_FORMAT_IDS`.
    A currency or accounting format is left as its stored number and
    named in `notes`: showing `1234567.891` where Excel shows `₩1,234,568` is
    a visible approximation, while showing `46260` where Excel shows a date is
    not an approximation at all -- it is a different fact.
    """
    bold_fonts: set[int] = set()
    number_formats: dict[int, str] = {}
    bold_styles: set[int] = set()
    custom: dict[int, str] = {}
    font_index = 0
    elements, capped = _elements(data)
    for element in elements:
        name = _local(element, _SPREADSHEET_NS)
        if name == "numFmt":
            custom[_declared_count(element.get("numFmtId"), -1)] = element.get("formatCode", "")
        elif name == "font":
            # Counted by document order, which IS the index a `cellXfs` entry's
            # `fontId` refers to. `numFmt` elements are read the same way but
            # keyed by their own declared id, because those are not positional.
            #
            # `_toggle_on()` and not `is not None`: `<font><b val="0"/></font>`
            # is a font that is NOT bold, and reading the element's presence
            # made every such cell bold -- the same inversion the document
            # half had, in the same module, against the note two screens down
            # that promises "the file's BOLD is shown".
            if _toggle_on(element.find(f"{_SPREADSHEET_NS}b"), "val"):
                bold_fonts.add(font_index)
            font_index += 1
        elif name == "cellXfs":
            _read_cell_xfs(element, custom, bold_fonts, number_formats, bold_styles)
    return number_formats, bold_styles, capped


def _read_cell_xfs(element, custom, bold_fonts, number_formats, bold_styles) -> None:
    """Fills the two style lookups from the `cellXfs` element's own children.

    Read from the element rather than by counting `xf` end-events, and that is
    the whole reason this is a function: `cellStyleXfs` holds `xf` elements
    too, and only `cellXfs`' own children are what a cell's `s` attribute
    indexes. Counting events would offset every style by the length of the
    other list -- silently, since both lists are full of plausible values.
    """
    for index, xf in enumerate(element):
        format_id = _declared_count(xf.get("numFmtId"), 0)
        kind = _format_kind(format_id, custom.get(format_id))
        if kind is not None:
            number_formats[index] = kind
        if _declared_count(xf.get("fontId"), 0) in bold_fonts:
            bold_styles.add(index)


def _format_kind(format_id: int, code: str | None) -> str | None:
    if code:
        if _ELAPSED_CODE_RE.search(_FORMAT_QUOTED_RE.sub("", code)):
            return "duration"
        bare = _FORMAT_LITERAL_RE.sub("", code).lower()
        if "%" in bare:
            return "percent"
        if "y" in bare or "d" in bare:
            return "date"
        if "h" in bare or "s" in bare:
            return "time"
        return None
    if format_id in _PERCENT_FORMAT_IDS:
        return "percent"
    if format_id in _DATE_FORMAT_IDS:
        return "date"
    if format_id in _ELAPSED_FORMAT_IDS:
        return "duration"
    if format_id in _TIME_FORMAT_IDS:
        return "time"
    return None


def _format_serial(value: float, kind: str, raw: str) -> str:
    """An Excel date/time serial -> the text Excel shows, or `raw`.

    Its own function because THE 1900 LEAP-YEAR CORRECTION is three branches
    and `_format_number()` is already at the complexity ceiling. `_EXCEL_EPOCH`
    is two days back so that serials from 61 on absorb Excel's phantom
    29 February 1900, which means serials 1..59 come out one day EARLY and
    serial 60 comes out as a real date (1900-02-28) that is also what 59
    produces. openpyxl -- the writer this module's fixtures are modelled on --
    disagreed with the uncorrected form on exactly that range, and by
    `_format_kinds()`' own standard a date one day off is not a rougher fact
    but a different one.

    Only the whole-day part decides it, so a serial carrying a time of day is
    corrected by the day its date falls on. At or below 0 nothing is
    corrected: that is Excel's own degenerate region (it draws serial 0 as
    "1900-01-00" and cannot store a negative in a date cell at all), and there
    is no true date to move to.
    """
    whole = math.floor(value)
    if 0 < whole < _EXCEL_LEAP_SERIAL:
        value += 1
    try:
        moment = _EXCEL_EPOCH + timedelta(days=value)
    except (OverflowError, OSError, ValueError):
        return raw
    if kind == "time":
        return moment.strftime("%H:%M:%S")
    clock = moment.strftime(" %H:%M:%S") if moment.hour or moment.minute or moment.second else ""
    if whole == _EXCEL_LEAP_SERIAL:
        # Excel shows 29 February 1900 here and `datetime` cannot hold it, so
        # it is the one date this module writes rather than formats. The clock
        # half still comes from `moment`, which is the same time of day on the
        # day either side of a date that never was.
        return f"{_EXCEL_PHANTOM_DAY}{clock}"
    return moment.strftime("%Y-%m-%d") + clock


def _format_number(raw: str, kind: str | None) -> str:
    try:
        value = float(raw)
    except ValueError:
        return raw
    if not math.isfinite(value):
        # `float()` accepts `1e999` and `nan` and answers `inf`/`nan`, which
        # `_plain_number()`'s `int(value)` then refuses with `OverflowError`/
        # `ValueError` -- unhandled, out of the route, a 500 from a two-line
        # `<v>` element. The stored text is the honest answer for a cell whose
        # value is not a number anything downstream can render.
        return raw
    if kind == "duration":
        # The SAME refusal, over the value the arithmetic below produces
        # rather than over the one `float()` parsed -- this module's third bug
        # shape, the bound applied before the work that breaks it. The guard
        # above is true of `value` and `_elapsed()`'s `abs(value) * 86400`
        # manufactures a fresh infinity out of it above 2.0806e303, which
        # `round()` then refuses with the exact `OverflowError` that comment
        # exists to stop. Not a 500 (`preview()`'s backstop catches it) but
        # the whole workbook was replaced by "this file could not be
        # previewed", which is false about the file, and every request logged
        # a traceback.
        return _elapsed(value) if math.isfinite(value * 86400) else raw
    if kind in ("date", "time"):
        return _format_serial(value, kind, raw)
    if kind == "percent":
        # And the same one more time: `value * 100` is infinite above
        # 1.7977e306, and 9.99999999999999E+307 is Excel's OWN documented
        # maximum cell value, so this was reachable through a file Excel
        # itself writes with `numFmtId="9"` -- one toolbar click.
        scaled = value * 100
        return _plain_number(scaled) + "%" if math.isfinite(scaled) else raw
    return _plain_number(value)


def _elapsed(value: float) -> str:
    """A duration in days -> `H:MM:SS`, hours counted straight through.

    NOT `_EXCEL_EPOCH + timedelta(days=value)` and a `strftime`: that is a
    point on a clock, and the whole of an elapsed format (`[h]:mm:ss`,
    `numFmtId` 45-47) is that the hours are NOT wrapped at 24 -- Excel shows
    1.25 as `30:00:00` and the clock path showed `06:00:00`, which is a
    different number rather than a rougher one. Arithmetic on seconds rather
    than on `timedelta`, so a value outside `datetime`'s range is a long
    string and not an `OverflowError` -- true of every value `datetime` cannot
    hold and NOT of every finite `float`, which is what this sentence claimed
    for one round: `abs(value) * 86400` is itself infinite above 2.0806e303
    and `round(inf)` raises. `_format_number()` is where that is refused,
    because only it has the file's own text to fall back to.
    """
    sign = "-" if value < 0 else ""
    total = round(abs(value) * 86400)
    hours, rest = divmod(total, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{sign}{hours}:{minutes:02d}:{seconds:02d}"


def _plain_number(value: float) -> str:
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    # The stored value is what the cell holds, and rounding it here would
    # invent a precision decision the file never made -- so the precision is
    # spelled out at 15 significant digits, which is what a float64 carries.
    # It used to be a bare `f"{value:g}"`, and `%g`'s DEFAULT precision is SIX:
    # 100000.25 rendered as `100000` and 1234567.891 as `1.23457e+06`, under
    # this comment and under the reader-facing note that says the stored
    # number is shown "at full precision". Fifteen and not `repr()` because
    # `_format_number()` reaches here through `value * 100` for a percentage,
    # and `repr(0.4237 * 100)` is `42.370000000000005` -- the float's own
    # shortest round-trip, and a precision the FILE did not make either.
    return f"{value:.15g}" if abs(value) >= 1e-4 else repr(value)


def _shared_strings(archive: zipfile.ZipFile) -> tuple[list[str], bool]:
    """`(strings, reading stopped)` off `xl/sharedStrings.xml`.

    The second half is REPORTED rather than swallowed, because a shared string
    this reader never got to is a BLANK CELL on screen (`_read_cell()` refuses
    an index it cannot check against what it indexes) and a column of blanks
    is read as data. Bounded by `_INDEX_BYTE_LIMIT`, not `_MEMBER_BYTE_LIMIT`:
    see there for why this part is one no display budget reaches.
    """
    if "xl/sharedStrings.xml" not in archive.namelist():
        # openpyxl-written workbooks use inline strings and have no shared
        # table at all; Excel-written ones always do. Both shapes are read.
        return [], False
    try:
        handle = archive.open("xl/sharedStrings.xml")
    except (KeyError, *_MEMBER_READ_ERRORS) as exc:
        raise OfficePreviewError("This file could not be read -- it may be corrupt.") from exc
    strings: list[str] = []
    truncated = False
    consumed = 0
    # STREAMED and cleared, the same shape `_read_sheet()` uses, rather than
    # `_elements()` over the whole part: a `<si>` this reader has already taken
    # the text out of is 200 bytes of ElementTree it has no further use for.
    # Measured on 4 MiB of `<si>`: 97.7 MB held whole against 23.4 MB cleared.
    with handle:
        part = _XmlPart()
        while True:
            chunk = _next_chunk(handle)
            if not chunk:
                break
            consumed += len(chunk)
            part.feed(chunk)
            for element in part.drain():
                if _local(element, _SPREADSHEET_NS) != "si":
                    # Only the `<si>`, never its own `<t>`/`<r>` children:
                    # end events arrive innermost-first, so clearing every
                    # drained element wipes each `<t>`'s text before the `<si>`
                    # that owns it is read. `si.clear()` frees them anyway.
                    continue
                strings.append(_clip(_si_text(element)))
                element.clear()
            if consumed > _INDEX_BYTE_LIMIT:
                # `>`, and then CONFIRMED, because the note this flag prints
                # ("some cells are shown empty") is a claim about the file and
                # not about the reader's arithmetic. It was `>=` and unconfirmed
                # for one round, so a table whose decompressed size landed on
                # exactly `_INDEX_BYTE_LIMIT` -- or anywhere inside the chunk
                # that crossed it -- had every `<si>` collected and was still
                # reported as cut. Every other cap here is `>`
                # (`_read_capped()`, `_read_sheet()`, `_document_blocks()`); the
                # extra probe is what the 64 KiB read granularity costs, and it
                # is one bounded read that is thrown away.
                truncated = bool(_next_chunk(handle))
                break
    return strings, truncated


def _si_text(element: ET.Element) -> str:
    """The cell's own `<t>` descendants joined -- a shared string split across
    `<r>` runs (any string Excel wrote with mixed formatting) is one value, not
    several.

    **`<rPh>` is not one of them**, and a whole-subtree `iter()` cannot tell
    its `<t>` from the value's. `<rPh>` is the phonetic hint Excel writes
    automatically whenever text is entered through a CJK IME -- a reading
    Excel shows ABOVE the text or not at all, never as part of the value -- so
    `<si><t>日本橋</t><rPh><t>ニホンバシ</t></rPh></si>` rendered `日本橋ニホンバシ`
    in a cell that holds `日本橋`. Same nested-element-wearing-a-familiar-tag
    shape as `<w:sectPrChange>`/`<w:pPrChange>` on the document half, and it
    matters here specifically: this wiki's content is substantially Korean and
    the same element is written for Korean phonetic input. Both the shared and
    the `inlineStr` path go through this one function.
    """
    phonetic = {node for hint in element.iter(f"{_SPREADSHEET_NS}rPh") for node in hint.iter(f"{_SPREADSHEET_NS}t")}
    return "".join(node.text or "" for node in element.iter(f"{_SPREADSHEET_NS}t") if node not in phonetic)


def _merge_map(elements: list[ET.Element], rows) -> dict[tuple[int, int], tuple[int, int]]:
    """`<mergeCell ref="A1:D1"/>` -> `(declared height, clipped colspan)` per anchor.

    It used to return a second value, the SET of coordinates the honoured
    merges cover, and `_apply_merges()` suppressed a cell whose coordinate was
    in it. That set is a statement about the file's declared ranges, not about
    the table that gets emitted, and the two part company on any file whose
    merges overlap or whose `<row>` elements are not in ascending order --
    both of which shear the grid (see `_apply_merges()`, which now derives
    coverage from the spans it has actually emitted instead). Nothing needs
    the set any more, so nothing materialises it.

    Only available for sheets small enough to be read to the end:
    `mergeCells` follows `sheetData` in schema order, so a sheet cut off at
    the row cap has none. That is a deliberate trade -- reading a 30,000-row
    sheet to its end to recover two merges costs the whole sheet.

    **Bounded by the cells this preview will RENDER, never by the range the
    file declares**, which is the entire reason `rows` is a parameter. The
    loop used to run `range(top, bottom + 1) x range(left, right + 1)` over
    the declared range, and `<mergeCell ref="A1:XFD1048576"/>` -- what Excel
    writes when someone selects a whole sheet and hits Merge & Center -- is
    16384 x 1048576 = 17 billion coordinates out of a 1,029-byte attachment.
    Measured before this: >2.4 GB of RSS and still climbing when the process
    was killed at 40 s, on one unauthenticated GET, in the one process that
    serves the wiki. `_MEMBER_BYTE_LIMIT` cannot help -- the file is a
    kilobyte. Three things bound it now:

    * **the anchor must be a cell that rendered.** A span whose top-left is
      not on screen has nothing to put a `colspan` on, so honouring its
      `covered` set could only ever delete a cell from a row that had one --
      which is exactly what happened for a merge starting on a row Excel wrote
      no `<row>` element for: `A2:A4` over a sheet with rows 1 and 3 dropped
      row 3's `A` and shifted `B`/`C` left under the wrong headers, silently.
      A cell must never vanish under a span that is not visible.
    * **the range is clipped to the window** -- the rows actually rendered
      (sparse, so intersected by value rather than counted) and
      `_MAX_COLUMNS`. A merge clipped this way keeps a truthful span:
      `_apply_merges()` recounts the rowspan against the rendered rows, and
      the colspan is the number of columns the span really covers here.
    * **a total budget of one pass over the window.** Merges in a valid
      workbook do not overlap, so every honoured merge together cannot cover
      more than the window's own cells; a file that asks for more is
      contradicting itself and gets the merges that fit.
    """
    rendered = {(number, index) for number, cells in rows for index in range(len(cells))}
    numbers = sorted({number for number, _cells in rows})
    spans: dict[tuple[int, int], tuple[int, int]] = {}
    # The window this preview will RENDER, not the caps it could have used:
    # `_MAX_ROWS` is a per-sheet ceiling that the workbook-wide cell budget
    # normally stops long before, so spending it here would let a sheet of
    # three rows pay for a thousand.
    budget = max(1, len(rows)) * _MAX_COLUMNS
    for element in elements:
        if _local(element, _SPREADSHEET_NS) != "mergeCell":
            continue
        corners = _merge_corners(element.get("ref", ""))
        if corners is None:
            continue
        top, left, bottom, right = corners
        if (top, left) not in rendered:
            continue
        spanned = numbers[bisect_left(numbers, top) : bisect_right(numbers, bottom)]
        columns = range(left, min(right, _MAX_COLUMNS - 1) + 1)
        # The area is COUNTED, never materialised -- `len()` on two ranges,
        # which is what makes a whole-sheet `A1:XFD1048576` cost the same
        # arithmetic as `A1:B2`.
        area = len(spanned) * len(columns)
        if area > budget:
            break
        budget -= area
        spans[(top, left)] = (bottom - top + 1, len(columns))
    return spans


def _merge_corners(ref: str) -> tuple[int, int, int, int] | None:
    """`"A1:D2"` -> `(top, left, bottom, right)`, 0-based, or `None`.

    `None` for anything that is not two real cell references in order --
    including the ones a hostile file writes, which `_CELL_REF_RE` refuses by
    length before `int()` is asked to convert 5,000 digits and raise.
    """
    start, _, end = ref.partition(":")
    first, last = _CELL_REF_RE.match(start), _CELL_REF_RE.match(end)
    if first is None or last is None:
        return None
    top, bottom = int(first.group(2)) - 1, int(last.group(2)) - 1
    left, right = _column_index(start, 0), _column_index(end, 0)
    if bottom < top or right < left:
        return None
    return top, left, bottom, right


@dataclass(frozen=True)
class _SheetList:
    """What `xl/workbook.xml` says the workbook's sheets are.

    `targets`: `(sheet name, part name)` in workbook order, worksheets only.
    `index_capped`: an index part was cut by bytes or stopped by elements, so
    this list may be short -- see `_sheet_targets()`.
    `undrawn`: how many `<sheet>` entries were CHART or DIALOG sheets. Counted
    rather than silently skipped, because a tab that is not on screen is a
    difference from Excel and this feature says those out loud.
    `hidden_states`: per RESOLVED target, in the same order as `targets`,
    whether the file hides it. A list and not one flag, because only the
    first `_MAX_SHEETS` of `targets` are drawn: a workbook of six sheets whose
    hidden one is fifth set a single `hidden=True` and printed "sheets the
    file hides are shown here" about a tab that is not on screen -- and this
    field's own line used to say the flag meant one IS. `_read_spreadsheet()`
    slices it by the same bound it slices `targets` by, so the sentence is
    about what the reader is looking at.
    """

    targets: list[tuple[str, str]]
    index_capped: bool
    undrawn: int = 0
    hidden_states: list[bool] = field(default_factory=list)


def _sheet_targets(archive: zipfile.ZipFile) -> _SheetList:
    """The workbook's sheet list, resolved to the parts that hold them.

    Resolved through `xl/_rels/workbook.xml.rels` rather than assuming
    `xl/worksheets/sheetN.xml`: the numbering does not have to match the tab
    order, and a workbook whose first tab is `sheet3.xml` is ordinary.

    The second half is REPORTED for the same reason `_shared_strings()`'
    is, and both truncation flags here were dropped on the floor for one
    round: a cut in either part loses whole SHEETS -- a `<sheet>` past the cut
    in `xl/workbook.xml`, or one whose relationship is past the cut in the
    `.rels` -- and "Showing the first 4 of N sheets" is then counted off a
    list this reader already shortened, so it cannot say so either.
    """
    data, truncated = _read_capped(archive, "xl/workbook.xml", _INDEX_BYTE_LIMIT)
    # `_clip()`, like every other string this module takes out of a file.
    # `xl/workbook.xml` is bounded only by `_MEMBER_BYTE_LIMIT`, and a sheet
    # name is now emitted THREE times per sheet (the tab, the pane's heading
    # and the `<caption>`): four 900,001-character names in a 5,565-byte
    # workbook rendered a 7,202,662-byte fragment, none of it visible --
    # `.office-tab > span` clips at 14rem and `.sr-only` hides the caption
    # outright. Excel's own maximum is 31 characters; `_MAX_TEXT` is the
    # limit every other string here already gets, and one limit is easier to
    # keep true than two.
    workbook_elements, workbook_capped = _elements(data)
    sheets = [
        (
            _clip(element.get("name") or "Sheet"),
            element.get(f"{_OFFICE_REL_NS}id") or "",
            (element.get("state") or "").strip().lower(),
        )
        for element in workbook_elements
        if _local(element, _SPREADSHEET_NS) == "sheet"
    ]
    rels_data, rels_truncated = _read_capped(archive, "xl/_rels/workbook.xml.rels", _INDEX_BYTE_LIMIT)
    rels_elements, rels_capped = _elements(rels_data)
    targets = {
        element.get("Id") or "": (element.get("Target") or "", element.get("Type") or "")
        for element in rels_elements
        if _local(element, _PACKAGE_REL_NS) == "Relationship"
    }
    names = set(archive.namelist())
    resolved: list[tuple[str, str]] = []
    hidden_states: list[bool] = []
    undrawn = 0
    for name, relationship_id, state in sheets:
        target, kind = targets.get(relationship_id, ("", ""))
        if not target:
            continue
        if kind.rsplit("/", 1)[-1].lower() in _UNDRAWN_SHEET_KINDS:
            # A chart sheet's part resolves and holds no `<sheetData>`, so it
            # became a tab asserting "This sheet is empty." about a sheet that
            # holds a chart -- and spent one of `_MAX_SHEETS` doing it.
            undrawn += 1
            continue
        part = target[1:] if target.startswith("/") else f"xl/{target}"
        if part in names:
            resolved.append((name, part))
            hidden_states.append(state in _HIDDEN_SHEET_STATES)
    # Four flags, one answer: either index part can be cut by BYTES
    # (`_INDEX_BYTE_LIMIT`) or stopped by ELEMENTS (`_MAX_INDEX_ELEMENTS`), and
    # all four lose sheets the same way -- which is what `_sheet_list_notes()`
    # says instead of counting off a list this reader already shortened.
    return _SheetList(
        targets=resolved,
        index_capped=truncated or rels_truncated or workbook_capped or rels_capped,
        undrawn=undrawn,
        hidden_states=hidden_states,
    )


def _row_number(element: ET.Element, previous: int) -> int:
    """The 0-based row number off `<row r="...">`, or the next one along.

    The fallback is not defensive padding: `r` is optional in ECMA-376 and
    real exporters omit it, in which case position IS the row -- the row
    twin of `_column_index()`'s own fallback. It is also what an `r` OUTSIDE
    the sheet's address space gets, which is the row twin of the refusal
    `_CELL_REF_RE` already performs on a cell reference: this used to be a
    bare `int()`, and a bare `int()` bounds nothing a reader would call a row
    number (see `_ROW_REF_RE` for what a 4,000-digit `r` cost).

    Every value this returns is a real 0-based address, `0 <=
    number < _MAX_ROW_NUMBER` -- including the fallback, which is clamped
    rather than allowed to walk past the last row Excel has. The clamp can
    only bind on a file that declared the very last row and then omitted `r`
    on the next one, where two rows sharing a number is the smaller lie.
    """
    match = _ROW_REF_RE.match(element.get("r") or "")
    if match is not None:
        number = int(match.group(0))
        if 1 <= number <= _MAX_ROW_NUMBER:
            return number - 1
    return min(max(previous + 1, 0), _MAX_ROW_NUMBER - 1)


def _row_in_window(rows: list, widest: int, budget: int, *, truncated: bool) -> bool:
    """Whether this sheet may still READ a `<row>` -- the three ways it may not.

    Its own function because the three are one question (`_read_sheet()` asks
    it once per row) and because the answer's negation is what makes
    `truncated` true: the ARRIVAL of a row this reader will not render.
    """
    return not truncated and len(rows) < _MAX_ROWS and len(rows) * widest < budget


def _collect_merge(tail: list[ET.Element], rows, element: ET.Element, *, rows_final: bool) -> tuple[bool, int]:
    """Keeps one `<mergeCell>` if `_merge_map()` could still honour it.

    Returns `(keep reading, elements freed)`. The second half used to be the
    caller's, as `standing -= len(element)` under a comment saying it accounted
    for what the clear released -- and it cannot: the clear happens HERE, so
    `len(element)` is 0 by construction on the way out (instrumented over 2,640
    dropped merges: `{0}` was the entire set of values observed). Worse, that
    line sat under `if not kept`, and the path that actually drops-and-continues
    returns `True`, so the one case with something to account for never reached
    it. Counted before the clear and reported, the way the `<row>` arm does it.

    HOW MANY merge elements there are is a quantity the file declares, and it
    was the last one in this module taken on trust. `_merge_map()` bounds the
    work each merge costs, but a merge it will never honour still had to be
    parsed and held: 140,000 `<mergeCell ref="A1:A2"/>` on a two-row sheet is
    a 9,205-byte attachment that cost 341 ms and 53.9 MB of traced heap
    (measured), and 8 ms and 1.5 MB with this bound.

    The bound is `_merge_map()`'s own window budget -- it can honour at most
    one merge per cell of the window it spends -- so nothing that could have
    been shown is dropped.

    **That window is only knowable once `<sheetData>` has closed, and the
    ORDER it closes in is a fact the FILE declares.** This docstring used to
    settle it with "`mergeCells` follows `sheetData` in schema order, so `rows`
    is final by the time any of this runs", which is the module's own recurring
    shape one more time: a bound applied before the quantity it depends on
    exists. A sheet that writes its merge list FIRST has `rows` empty, so the
    budget is `1 x _MAX_COLUMNS`, `False` came back inside the first 64 KiB
    chunk and the read stopped BEFORE a single `<row>` was fed -- measured, a
    1,401-byte `.xlsx` of 3,000 merges then 20 rows rendered "This sheet is
    empty." with `truncated`, `capped` and `wide` all false, so `notes` told
    the reader the workbook was complete. `False` therefore only ever means
    "stop reading" once the caller has seen `</sheetData>`; before that the
    surplus merge is dropped and cleared and the read goes on, bounded by
    `_MEMBER_BYTE_LIMIT` like every other part.

    `False` means "and there is no point reading further", which is what stops
    the caller feeding the parser.
    """
    if len(tail) >= max(1, len(rows)) * _MAX_COLUMNS:
        # Cleared for the same reason a read row is: an element this reader
        # has no further use for, whose 27 bytes of XML would otherwise be
        # held for the whole walk.
        freed = sum(1 for _node in element.iter()) - 1
        element.clear()
        return not rows_final, freed
    tail.append(element)
    return True, 0


def _stream_sheet(handle, strings: list[str], styles, budget: int, text: _TextBudget):
    """Decompresses one worksheet part, stopping at the first cap it hits.

    Returns `(rows, merge elements, truncated, capped, wide, hidden parts)` -- the reading
    half of `_read_sheet()`, split out so the assembling half (sorting, merges,
    the `Sheet`) reads as the one pass it is.

    Rows are kept as `(sheet row number, cells)`, not a bare list: a
    worksheet's rows are SPARSE (`<row r="1">` then `<row r="3">` -- Excel
    writes no element for an empty row), so list position and row number
    diverge the moment a sheet has a blank line in it. An earlier version keyed
    merges by position and put `A9:C9`'s span on the eleventh row's first cell,
    three rows below the one the file actually merged.
    """
    number_formats, bold_styles = styles
    rows: list[tuple[int, list[Cell]]] = []
    tail: list[ET.Element] = []
    merges_full = False
    rows_final = False
    truncated = False
    capped = False
    wide = False
    consumed = 0
    widest = 0
    row_number = -1
    #: Elements drained and not yet freed -- see `_MAX_LIVE_ELEMENTS`. The
    #: display caps here are all counted in `<row>` elements, so a part that
    #: holds none of them met no cap at all and expanded to whatever
    #: `_MEMBER_BYTE_LIMIT` bytes of junk decompress to.
    standing = 0
    #: Whether this sheet draws anything Excel does not: a `<row hidden="1">`
    #: or a `<col hidden="1">`. Nothing here reads a visibility flag to ACT on
    #: -- a hidden row is still the file's content and a reader who opened the
    #: preview asked for it -- but a preview that shows a different document
    #: from Excel's and says nothing is the class this module's notes policy
    #: exists to refuse. `<row hidden="1">` is also what an applied AutoFilter
    #: and a collapsed outline group write, so the sheet a reader sees in Excel
    #: can be a strict subset of this one.
    hidden_parts = False
    #: Whether this worksheet carries a `<drawing r:id>` -- a chart, a picture
    #: or a shape anchored on it. Read for one reason: a sheet that holds only
    #: a drawing produces no `<row>`, and the macro then prints "This sheet is
    #: empty." about the tab that is the point of the workbook. That is the
    #: exact false statement `_UNDRAWN_SHEET_KINDS` was added to stop, and it
    #: was reachable through the commoner route -- `ws.add_chart()` and Excel's
    #: own dashboard sheet are ordinary WORKSHEETS, `Type=.../worksheet`, not
    #: chart sheets. Never read to act on the drawing itself: nothing here
    #: renders one.
    drawing = False
    with handle:
        part = _XmlPart()
        while True:
            chunk = _next_chunk(handle)
            if not chunk:
                break
            consumed += len(chunk)
            part.feed(chunk)
            drained = part.drain()
            standing += len(drained)
            for element in drained:
                tag = _local(element, _SPREADSHEET_NS)
                # Recorded ALONGSIDE the chain below rather than as an arm of
                # it: this is one fact about the sheet as a whole, not a step
                # in reading its rows, and an `|=` keeps the branch count of
                # this loop where it was.
                drawing |= tag == "drawing"
                if tag == "col":
                    # `<cols>` is not read for widths -- the file's own column
                    # widths are not shown, which `notes` already says -- so
                    # this is the only thing it is read for.
                    hidden_parts = hidden_parts or _is_true(element.get("hidden"))
                elif tag == "row":
                    hidden_parts = hidden_parts or _is_true(element.get("hidden"))
                    row_number = _row_number(element, row_number)
                    if _row_in_window(rows, widest, budget, truncated=truncated):
                        cells, clipped = _read_row(element, strings, number_formats, bold_styles, text)
                        rows.append((row_number, cells))
                        # The grid is a RECTANGLE: every row is padded out to
                        # the widest one, so a row costs the sheet's width and
                        # not its own cell count. An empty `<row/>` costs a
                        # full row too -- it is still a `<tr>` the macro pads.
                        widest = max(widest, len(cells), 1)
                        wide = wide or clipped
                    else:
                        # The ARRIVAL of a row this reader will not render is
                        # what makes the note true. `len(rows) >= _MAX_ROWS`
                        # cannot tell a sheet of exactly `_MAX_ROWS` rows from
                        # a longer one, and told the first that it was the
                        # second.
                        truncated = True
                    # Counted BEFORE the clear, because what the clear frees
                    # is exactly the row's own subtree; the shell itself stays
                    # a child of `<sheetData>` and goes on standing.
                    standing -= sum(1 for _node in element.iter()) - 1
                    element.clear()
                elif tag == "sheetData":
                    # The row window is final HERE and nowhere earlier, which
                    # is what `_collect_merge()`'s bound depends on. A merge
                    # list that arrives before it is a file contradicting schema
                    # order, and there the surplus merge is dropped rather than
                    # the read stopped: stopping cost the sheet every row it had
                    # not reached yet, silently.
                    rows_final = True
                elif tag == "mergeCell":
                    # `freed` and not `len(element)`: the clear happens inside
                    # `_collect_merge()`, so anything measured here is measured
                    # after it. The element itself stays a child of
                    # `<mergeCells>` and goes on standing, which is why the
                    # count is of its subtree and not of it.
                    kept, freed = _collect_merge(tail, rows, element, rows_final=rows_final)
                    merges_full = not kept
                    standing -= freed
            capped = consumed > _MEMBER_BYTE_LIMIT or standing > _MAX_LIVE_ELEMENTS
            if truncated or merges_full or capped:
                # Stop DECOMPRESSING, not just stop collecting: this is what
                # makes a huge sheet cost the same as a small one, and it is
                # why merges are missing from a sheet cut off at the row cap
                # (they follow `sheetData`). The same rule now ends the merge
                # list itself, so the tree the parser holds is bounded by one
                # chunk rather than by the file.
                break
    return rows, tail, truncated, capped, wide, hidden_parts, drawing


def _read_sheet(
    archive: zipfile.ZipFile, name: str, part: str, strings: list[str], styles, budget: int, text: _TextBudget
) -> Sheet:
    """One sheet, bounded by `budget` GRID cells as well as by the per-sheet caps.

    `budget` is this sheet's slice of the workbook-wide `_MAX_CELLS`; see
    `_read_spreadsheet()` for how it is divided, and `grid_cells()` for the
    unit. Spent twice, in the same unit both times:

    * here, against `len(rows) * widest`, to stop READING rows whose cells
      the fragment would not be allowed to emit. Approximate on the high side
      only where a merge makes the sheet wider than any row's own cell count;
    * exactly, in `_apply_merges()`, which knows the final width and clips the
      rows to it.

    This used to charge `len(cells)` -- the cells READ off a `<row>` -- while
    the macro emits `len(row.cells) + row.padding`. On a ragged sheet those
    are not the same number: one 40-column row followed by 899 one-cell rows
    cost 900 of the budget and rendered 35,960 cells (measured, from 5,940
    bytes), and four such sheets rendered 160,000 against a 24,000-cell
    budget with `truncated` false on every one of them.
    """
    try:
        handle = archive.open(part)
    except (KeyError, *_MEMBER_READ_ERRORS) as exc:
        raise OfficePreviewError("This file could not be read -- it may be corrupt.") from exc
    read = _stream_sheet(handle, strings, styles, budget, text)
    rows, tail, truncated, capped, wide, hidden_parts, drawing = read
    # ASCENDING, before anything reasons about what a `rowspan` reaches. A
    # `<row>` element out of order is not a shape Excel writes and is a shape
    # a hostile file can: a span anchored on a row emitted BELOW the row it
    # covers can never reach it, so the covered cell vanished and the rest of
    # its row slid left under the wrong column letters. Sorted by row number
    # and stable, so two rows the file gave the same number keep their file
    # order and are simply two rows.
    rows.sort(key=lambda entry: entry[0])
    spans = _merge_map(tail, rows)
    merged, columns, overflowed = _apply_merges(rows, spans, budget)
    return Sheet(
        name=name,
        rows=merged,
        columns=columns,
        # Two ways for a row not to be shown, one note: the file kept going
        # past the caps, or the budget could not pay for the width the merges
        # gave this sheet. Both are "only the first N rows are shown", which
        # is what the reader needs to know either way.
        truncated=truncated or overflowed,
        capped=capped,
        wide=wide,
        hidden_parts=hidden_parts,
        drawing=drawing,
    )


def _read_row(
    element: ET.Element, strings: list[str], number_formats: dict[int, str], bold_styles: set[int], text: _TextBudget
):
    """`(cells, refused_one)` for one `<row>`.

    The second half is REPORTED rather than left to be inferred from
    `len(cells)`, and the difference is a note that lies: a row of exactly
    `_MAX_COLUMNS` columns is full, not truncated, and `len(row) >=
    _MAX_COLUMNS` cannot tell those apart -- a sheet with exactly 30 columns,
    all 30 of them rendered, was told "Only the first 30 columns of a wide
    sheet are shown." `notes` is this feature's honesty mechanism, so a false
    entry in it costs more than the same off-by-one would anywhere else.

    **Every cell lands at its own COLUMN**, which is the column twin of the
    rule `_read_sheet()` enforces on rows by sorting them. This said "its own
    address" for a round, and an address has two halves: `_column_index()`
    reads `_CELL_REF_RE`'s `group(1)`, the letters, and no caller on this path
    reads `group(2)` at all. A cell's row is the enclosing `<row r>` and
    nothing compares the two, so `<row r="1"><c r="A7">` renders in gutter row
    1 (measured). That is deliberate and it is the reason the claim is stated
    per axis rather than dropped: the row half of a `<c r>` is redundant with
    the `<row r>` that contains it, Excel never writes the two disagreeing,
    and the gutter's number is the file's own either way -- while the COLUMN
    half has no such backstop, which is why it is enforced here.
    `r` on a `<c>` is an ADDRESS, and this used to pad forward and then append unconditionally:
    a reference that goes backwards or repeats -- `<c r="C1"/><c r="A1"/>`,
    which Excel does not write and a hostile file does -- landed at the next
    free slot instead of its own, so `A1`'s value rendered under column header
    **D** and everything after it shifted right, under the note "Row numbers
    and column letters are the sheet's own addresses."

    **A cell outside the window ends that CELL, not the row**, which is the
    same property one column further out and was the same hole. `return cells,
    True` on the first reference past column AN discarded every `<c>` after
    it, so `<c r="AO1"/><c r="A1"/><c r="B1"/>` rendered a `<tr>` with no cells
    in it at all -- under the note "only the first 40 columns are shown",
    which is false about a value in column A. A false entry in `notes` costs
    more than the same off-by-one anywhere else, because `notes` is what a
    reader checks the preview against.
    """
    cells: list[Cell] = []
    column = -1
    refused = False
    for node in element:
        if _local(node, _SPREADSHEET_NS) != "c":
            continue
        column = _column_index(node.get("r"), column)
        if column >= _MAX_COLUMNS:
            refused = True
            continue
        while len(cells) <= column:
            cells.append(Cell(text=""))
        cell = _read_cell(node, strings, number_formats, bold_styles)
        # The workbook-wide character budget, charged where the cell is put on
        # the grid rather than where its text was found: a shared string is
        # ONE object referenced by thousands of cells, so the cost is the
        # fragment's and only the fragment's. See `_MAX_GRID_TEXT`.
        cells[column] = replace(cell, text=text.take(cell.text)) if cell.text else cell
    return cells, refused


def _read_cell(node: ET.Element, strings: list[str], number_formats: dict[int, str], bold_styles: set[int]) -> Cell:
    style = _declared_count(node.get("s"), -1)
    bold = style in bold_styles
    cell_type = node.get("t", "n")
    value = node.find(f"{_SPREADSHEET_NS}v")
    raw = (value.text or "") if value is not None else ""
    if cell_type == "s":
        index = _declared_count(raw, -1)
        if not 0 <= index < len(strings):
            # `>= 0` is not redundant: `strings[-1]` is not an error in Python,
            # it is the LAST shared string. `<c t="s"><v>-1</v></c>` showed a
            # reader a value from the other end of the file in a cell that
            # holds nothing (measured), which is the quiet kind of wrong this
            # module's `notes` policy exists to refuse -- an index the FILE
            # declares, used without being checked against what it indexes.
            return Cell(text="", bold=bold)
        return Cell(text=strings[index], bold=bold)
    if cell_type == "inlineStr":
        inline = node.find(f"{_SPREADSHEET_NS}is")
        return Cell(text=_clip(_si_text(inline)) if inline is not None else "", bold=bold)
    if cell_type == "b":
        # `t="b"` says "this cell's value is a boolean" (ECMA-376 §18.18.11),
        # and a boolean's lexical space is `{1, 0, true, false}` -- all four
        # are legal spellings of the same two values. This read `raw == "1"`
        # and mapped everything else to FALSE, so `<v>true</v>` rendered
        # **FALSE**: not a rougher account of the cell's value but the
        # negation of it, which is the distinction `_format_kinds()`' docstring
        # uses to justify converting anything at all. The three-way split is
        # what made it invisible -- the FALSE cells were right and only the
        # TRUE ones were wrong, so the column looked plausible. Case-folded
        # because it costs nothing and `TRUE` is what a hand-written file
        # says; a value that is not a boolean at all is blank, which is where
        # every other unreadable value on this path already lands.
        lexical = {"1": "TRUE", "true": "TRUE", "0": "FALSE", "false": "FALSE"}
        return Cell(text=lexical.get(raw.strip().lower(), ""), bold=bold)
    if cell_type in ("str", "e"):
        # `str` is a formula that produced text and `e` one that produced an
        # error (`#DIV/0!`); both already read as text and neither is a
        # number to right-align.
        return Cell(text=_clip(raw), bold=bold)
    if not raw:
        # A formula cell whose cached value the writer never filled in.
        # Blank is the honest answer -- the alternative is showing `=SUM(B4:C4)`
        # to a reader, which is worse than showing nothing -- and `notes`
        # says this can happen so a column of blanks is not read as data.
        return Cell(text="", bold=bold)
    # `_clip()` here and not only inside `_format_number()`: this was the ONE
    # branch that returned the file's own text unclipped, because
    # `_format_number()` hands `raw` back untouched whenever `float(raw)`
    # raises or answers a non-finite value -- a `<c>` with no `t` whose `<v>`
    # is not a number. Measured, one such cell reached the template at 200,001
    # characters, 100x the `_MAX_TEXT` this module's comments call "one cell",
    # bounded by nothing but the workbook text budget it would otherwise have
    # swallowed whole.
    return Cell(text=_clip(_format_number(raw, number_formats.get(style))), bold=bold, numeric=True)


def _apply_merges(rows, spans, budget) -> tuple[list[Row], int, bool]:
    """Turns `<mergeCell>` ranges into `colspan`/`rowspan`, in RENDER order.

    Returns `(rows, sheet width, overflowed)`. The width is what the A/B/C
    header row is built from, and it is the widest row's OCCUPIED column count
    -- not `max(len(row))`, which undercounts every merged row.

    **This runs the same anchoring algorithm the browser will**, which is the
    property the grid's straight right edge rests on and the one this used to
    approximate. A cell is suppressed because a `rowspan` THIS FUNCTION
    ALREADY EMITTED reaches down into its slot (`carry`, a countdown per grid
    column -- the same bookkeeping `office_preview.js`'s `buildIndex` keeps,
    and the same answer the suite's `_Slots` parser reaches from a
    per-coordinate occupied set), never because the file's declared merge
    ranges say the coordinate is covered. The two disagree on any file that contradicts itself, and each
    disagreement is a sheared grid -- values sliding left under column letters
    that no longer describe them, which is the failure `_merge_map()`'s "a
    cell must never vanish under a span that is not visible" rule exists to
    stop. Both were reproduced against the declared-coverage version:

    * `<row>` elements out of ascending order, plus one ordinary `A2:A5`
      merge, no overlap anywhere: `A5` vanished and `B5` rendered under column
      header **A** (slot widths [3, 2, 3] for a two-column sheet). The rowspan
      that suppressed it was anchored on the row emitted BELOW it, so it could
      never have reached it. `rows` is sorted by row number before it gets
      here for the same reason -- a `rowspan` only ever reaches downward.
    * overlapping merges `A1:B1`, `B1:C1`, `C1:D1` on a six-cell row: `B1:C1`
      was swallowed by the first span's own columns while its covered
      coordinates still counted as occupied, so `padding` came out 0 and the
      cell the file calls `E1` rendered under header **C** (widths [7, 5]).
      Here the second merge is simply never consulted -- the column it
      anchors on was already consumed -- and `C1:D1`, which does not overlap,
      is honoured.
    * two `<row r="3">` elements (widths [3, 3, 4]). `carry` is per emitted
      row, so a duplicate is just another row, occupied exactly as the browser
      will occupy it.

    A `rowspan` is CLAMPED to the rows this preview actually rendered, not
    copied from the file, and it is clamped TWICE -- once against the rows
    read, and again after the budget clip below deletes some of them. The two
    differ whenever a merge covers a row Excel wrote no element for (an empty
    row inside the range) or a row past the display cap: a `rowspan="2"` on
    the last rendered row reaches into a row that is not in the table, which
    the browser resolves by clipping the span to its row group -- so nothing
    on screen stretches, and what is lost is that the fragment stops
    describing the grid this function counted. The second clamp is the one
    that was missing, and it was missing in this module's own recurring shape:
    the bound was applied after the value that depends on it was computed.
    The clamp is a `bisect` over the rendered row numbers rather than a scan
    of them: the scan was O(rows) per span and a sheet may hold one span per
    rendered cell, which is 24 million comparisons at the budget's own limits.

    **`budget` is charged in the unit the FRAGMENT emits**, which is the whole
    reason it is a parameter here rather than only in `_read_sheet()`. See
    `grid_cells()`.
    """
    numbers = [row_number for row_number, _cells in rows]
    # `carry[column]` is how many FURTHER rows that grid column is still
    # occupied by a `rowspan` this function emitted above -- set to the span's
    # own height and decremented at the end of every row, so a `rowspan="3"`
    # blocks the next two. This is the whole of "what is really occupied":
    # nothing else can take a slot without a `<td>` in it.
    carry: dict[int, int] = {}
    built: list[tuple[int, list[Cell], int]] = []
    for position, (row_number, row) in enumerate(rows):
        line: list[Cell] = []
        # How many grid columns this row has to account for: its own cells,
        # and anything reaching into it from above -- a row that stopped at
        # its own last cell would be padded past a carried column and shear.
        reach = max((column + 1 for column, left in carry.items() if left), default=0)
        width = max(len(row), reach)
        column = 0
        occupied = 0
        while column < width:
            if carry.get(column):
                # Occupied from ABOVE, by a span already on screen: a grid
                # column this row fills without emitting anything into it.
                occupied += 1
                column += 1
                continue
            cell = row[column] if column < len(row) else _BLANK
            span = spans.get((row_number, column))
            if span is None:
                line.append(cell)
                occupied += 1
                column += 1
                continue
            height, colspan = span
            rowspan = max(1, bisect_left(numbers, row_number + height, position) - position)
            line.append(
                Cell(
                    text=cell.text,
                    colspan=colspan,
                    rowspan=rowspan,
                    bold=cell.bold,
                    numeric=cell.numeric,
                )
            )
            if rowspan > 1:
                for offset in range(colspan):
                    # `max`, not `=`. A span's colspan reaches over columns a
                    # TALLER span from an earlier row is still occupying (its
                    # own anchor column cannot be one, but the columns to its
                    # right can), and assigning there freed that column early:
                    # `C1:C5` then `A2:D3` reset `carry[2]` from 5 to 2, so
                    # row 4 emitted a `<td>` for a slot the browser still
                    # considers occupied and the row was laid out one column
                    # past the sheet's own width. A carry only ever grows.
                    carry[column + offset] = max(carry.get(column + offset, 0), rowspan)
            occupied += colspan
            column += colspan
        for key in carry:
            if carry[key]:
                carry[key] -= 1
        built.append((row_number, line, occupied))
    columns = min(max((occupied for _number, _line, occupied in built), default=0), _MAX_COLUMNS)
    # THE BUDGET, in the unit the macro emits. Every row is padded to
    # `columns`, so the grid's area is `len(rows) * columns` no matter how
    # ragged the file was -- and charging cells READ instead let a 5,940-byte
    # sheet (one 40-column row, then 899 one-cell rows) render 35,960 cells
    # against a 24,000-cell budget, with nothing in `notes` to say so. Clipped
    # here rather than estimated during the read because `columns` is only
    # knowable once the merges are applied. `max(1, ...)` cannot cost more
    # than one row of overshoot, and cannot cost even that as long as
    # `_MIN_SHEET_CELLS` (2,000) exceeds `_MAX_COLUMNS` (40) -- the smallest
    # budget any sheet is given still buys 50 of the widest rows there are.
    limit = max(1, budget // max(1, columns))
    overflowed = len(built) > limit
    if overflowed:
        del built[limit:]
        # THE CLAMP AGAIN, over the rows that survived. The first one runs
        # against `numbers` -- the full row list -- and this clip happens 30
        # lines later, so a surviving row kept a `rowspan` measured against
        # rows that were then deleted: the bound applied after the value that
        # depends on it, which is this module's own named bug class. A span
        # that reaches past the last `<tr>` is a claim about a row that is not
        # in the table (browsers clip it to the row group, so nothing on
        # screen stretches -- the fragment simply stops describing itself).
        built = [
            (number, [replace(cell, rowspan=min(cell.rowspan, len(built) - position)) for cell in line], occupied)
            for position, (number, line, occupied) in enumerate(built)
        ]
        # Recounted over what survived, so the header row is never wider than
        # the grid under it. It can only shrink, so the clip still holds.
        columns = min(max((occupied for _number, _line, occupied in built), default=0), _MAX_COLUMNS)
    return (
        [Row(number=number + 1, cells=line, padding=max(0, columns - occupied)) for number, line, occupied in built],
        columns,
        overflowed,
    )


def grid_cells(sheet: Sheet) -> int:
    """The AREA of the grid `_macros.html`'s `office_grid` lays out for `sheet`.

    `rows x columns`, and that is a rectangle rather than a sum because
    `Row.padding` makes it one: every row is padded out to the sheet's width,
    so a row costs the sheet's width whatever its own cell count was. The
    number of `<td>` that come out is this or fewer -- a `colspan`/`rowspan`
    covers several slots with one element -- so this bounds the payload as
    well as describing the layout.

    **The unit `_MAX_CELLS` is spent in**, defined once and in one place
    because it used to be written out by hand in three places in two different
    units: `_read_sheet()` charged cells READ (`len(cells)` off the `<row>`),
    the macro emitted `len(row.cells) + row.padding`, and on a ragged sheet
    those differ by a factor of `_MAX_COLUMNS`. Public for the same reason
    `column_label()` is: the tests assert against the definition rather than
    against a copy of it.

    The `<th>` gutter cell is deliberately NOT counted -- it is exactly one
    per row either way, `_MAX_CELLS` is pinned to a measurement of the grid's
    own body, and `_MAX_ROWS` is what bounds the one shape where it is the
    whole cost (a sheet of nothing but empty `<row/>` elements, which is
    `_MAX_ROWS` gutter cells and no grid at all).
    """
    return len(sheet.rows) * sheet.columns


def _text_budget_notes(text: _TextBudget, strings_capped: bool, styles_capped: bool) -> list[str]:
    """The three caveats about what a workbook's INDEX parts cost, said out loud.

    All three are refusals a reader can otherwise only find by comparing
    against Excel: a value cut at an ellipsis they did not expect, a cell that
    is empty because the shared string it points at was past
    `_INDEX_BYTE_LIMIT` -- a column of blanks reads as data unless something
    says otherwise -- and a DATE that is back to being the serial number
    `46260`, which `_format_kinds()`' docstring calls "not an approximation at
    all -- it is a different fact".

    The styles one was measured out of a hole rather than argued into
    existence: `_read_capped()` returns a truncation flag and this caller threw
    it away, so a `xl/styles.xml` cut before `</cellXfs>` left the workbook
    with no number formats at all, every date rendering as its serial, under
    the unconditional note that says "dates, times, elapsed durations and
    percentages are converted". `_INDEX_BYTE_LIMIT`'s own comment already
    promised this could not happen silently.
    """
    notes: list[str] = []
    if strings_capped:
        notes.append("This workbook stores more text than a preview reads, so some cells are shown empty.")
    if styles_capped:
        notes.append(
            "This workbook stores more cell formats than a preview reads, so dates, times and percentages "
            "are shown as the numbers the file stores."
        )
    if text.exhausted:
        notes.append("This workbook holds more text than a preview shows, so some values are cut short.")
    return notes


def _sheet_list_notes(listing: _SheetList) -> list[str]:
    """What the reader is told about the SET of sheets, before any of them.

    The two cannot be one sentence: `len(targets)` is a count taken off a list
    `_sheet_targets()` may already have shortened, so a workbook whose own
    `xl/workbook.xml` (or its `.rels`) ran past `_INDEX_BYTE_LIMIT` cannot
    describe its own cut with a number. Both flags were dropped on the floor
    for one round and neither sentence existed.
    """
    notes: list[str] = []
    if listing.index_capped:
        notes.append("This workbook's own sheet list is larger than a preview reads, so sheets may be missing.")
    if listing.undrawn:
        # A count of elements this reader saw, like every other number in these
        # sentences -- never one the file declared.
        notes.append(
            f"This workbook has {listing.undrawn} chart or dialog sheet"
            f"{'s' if listing.undrawn > 1 else ''}, which a preview does not draw."
        )
    if len(listing.targets) > _MAX_SHEETS:
        notes.append(f"Showing the first {_MAX_SHEETS} of {len(listing.targets)} sheets.")
    return notes


def _hidden_note(hidden_sheet_shown: bool, sheets: list[Sheet]) -> str | None:
    """The one sentence for everything on screen that Excel does not show.

    Nothing in this module reads a visibility flag in order to ACT on it: a
    hidden row is still the file's own content, the Download button hands the
    whole file over anyway, and a preview that quietly drops rows would be the
    same defect in the other direction. What it must not do is show a
    DIFFERENT document from Excel's and say nothing -- an applied AutoFilter
    and a collapsed outline group both write `<row hidden="1">`, so a filtered
    sheet previews as the unfiltered one, and the note that comes closest
    ("a gap in the numbers is a row the file left empty") actively teaches a
    reader that consecutive numbering means nothing was left out.

    One sentence and not three, because the three are the same fact about
    different axes and a reader needs the fact, not the axis.

    `hidden_sheet_shown` is a fact about the sheets ON SCREEN and not about
    the workbook: `_SheetList.hidden_states` covers every sheet the file
    lists, and a hidden one past `_MAX_SHEETS` printed this sentence with
    nothing hidden anywhere in front of the reader. Same rule as
    `hidden_parts`, which was already per drawn sheet.
    """
    if not hidden_sheet_shown and not any(sheet.hidden_parts for sheet in sheets):
        return None
    return "Rows, columns and sheets the file hides are shown here; Excel does not show them."


def _per_sheet_notes(sheets: list[Sheet], drawn_only: list[str]) -> list[str]:
    """The sentences that are about ONE sheet, in the order the tabs are in.

    PER SHEET, and naming the sheet. With tabs, three of the four sheets are
    off screen, so "a sheet was longer than 200 rows" no longer tells a reader
    which grid in front of them is the incomplete one -- and with a shared
    budget it is not even a fixed number any more.

    `drawn_only` names the tabs that are not there at all, and they come
    first: a sheet that was dropped is the largest difference from Excel on
    this list, and it is the one a reader cannot discover from the screen.
    """
    notes = [
        f"“{name}”: this sheet holds only a chart or a picture, which a preview does not draw." for name in drawn_only
    ]
    for sheet in sheets:
        if sheet.wide:
            notes.append(f"“{sheet.name}”: only the first {_MAX_COLUMNS} columns are shown.")
        if sheet.capped:
            notes.append(
                f"“{sheet.name}”: this sheet stores more data than a preview reads, so reading stopped "
                f"after {len(sheet.rows)} rows."
            )
        elif sheet.truncated:
            notes.append(f"“{sheet.name}”: only the first {len(sheet.rows)} rows are shown.")
    return notes


def _drop_drawing_only_sheets(archive: zipfile.ZipFile, sheets: list[Sheet]) -> tuple[list[Sheet], list[str]]:
    """`(the sheets to draw, the names of the ones that are only a drawing)`.

    A sheet whose whole content is a chart or a picture produces no `<row>`,
    and the macro says "This sheet is empty." about anything with no rows.
    That is the same false sentence `_UNDRAWN_SHEET_KINDS` exists to stop,
    reached by the commoner route: a dashboard sheet made with
    `ws.add_chart()` is an ordinary WORKSHEET and its relationship `Type` says
    so, so the type-keyed skip in `_sheet_targets()` cannot see it. Handled
    the same way that one is -- the tab is dropped and the fact is said out
    loud -- and NAMED, because unlike a chart sheet this one is picked out
    after reading and its name is in hand. A drawing on a sheet that also has
    rows keeps its tab: nothing about that one is false.
    """
    drawn_only = [sheet.name for sheet in sheets if sheet.drawing and not sheet.rows]
    kept = [sheet for sheet in sheets if not (sheet.drawing and not sheet.rows)]
    if not kept:
        # Every tab read was a drawing, so there is no grid to answer with and
        # `_read_spreadsheet()`'s "no sheets" refusal is the honest shape.
        # WHICH of the two, for the reason that refusal already spells out:
        # "No sheets could be found in this file" is a claim about the FILE.
        raise _no_content_error(
            archive,
            "xl/media/",
            "Every sheet a preview reads from this workbook holds only a chart or a picture, "
            "which a preview does not draw.",
        )
    return kept, drawn_only


def _read_spreadsheet(archive: zipfile.ZipFile) -> Preview:
    listing = _sheet_targets(archive)
    targets, index_capped = listing.targets, listing.index_capped
    if not targets:
        # WHICH of the two, because "no sheets could be found in this file" is
        # a statement about the FILE and it is false when the cut is this
        # reader's own: `xl/workbook.xml` (or its `.rels`) running past
        # `_INDEX_BYTE_LIMIT` before the first readable `<sheet>` entry lands
        # here rather than on the note `_sheet_list_notes()` prints, so the
        # flag existed and was simply unreachable on the total-cut path.
        raise _no_content_error(
            archive,
            "xl/media/",
            "This workbook's own sheet list is larger than a preview reads, so no sheets could be read."
            if index_capped
            else "No sheets could be found in this file.",
        )
    strings, strings_capped = _shared_strings(archive)
    styles: tuple[dict[int, str], set[int]] = ({}, set())
    styles_capped = False
    if "xl/styles.xml" in archive.namelist():
        style_data, styles_capped = _read_capped(archive, "xl/styles.xml", _INDEX_BYTE_LIMIT)
        number_formats, bold_styles, styles_elements_capped = _format_kinds(style_data)
        styles = (number_formats, bold_styles)
        # Two units, one sentence: the part was cut at `_INDEX_BYTE_LIMIT`
        # bytes, or the parse was stopped at `_MAX_INDEX_ELEMENTS`. Either way
        # the formats past the cut are missing and every date they governed is
        # back to being a serial, which is what the note says.
        styles_capped = styles_capped or styles_elements_capped
    shown = targets[:_MAX_SHEETS]
    sheets: list[Sheet] = []
    remaining = _MAX_CELLS
    # One budget for the whole workbook, in the unit the fragment emits.
    # See `_MAX_GRID_TEXT`.
    text = _TextBudget(_MAX_GRID_TEXT)
    for position, (name, part) in enumerate(shown):
        # Every later sheet is holding `_MIN_SHEET_CELLS` back, so an enormous
        # first sheet cannot leave tab 4 empty.
        reserved = _MIN_SHEET_CELLS * (len(shown) - position - 1)
        sheet = _read_sheet(archive, name, part, strings, styles, max(_MIN_SHEET_CELLS, remaining - reserved), text)
        sheets.append(sheet)
        # Charged for what the fragment actually emits, padding included --
        # that is the quantity the reader's browser and this process both pay,
        # and now also the quantity `_read_sheet()` spent to produce it.
        remaining -= grid_cells(sheet)
    sheets, drawn_only = _drop_drawing_only_sheets(archive, sheets)
    notes = [
        # Named one attribute at a time rather than by the family, because
        # "fonts are not shown" was the almost-true kind: `_read_cell()` reads
        # `<b/>` off the cell's style and the macro emits `class="office-b"`,
        # so the file's BOLD is shown and has been all along (the vault's own
        # `2026-집행원장.xlsx` has 90 bold cells). A reader who checks one
        # sentence of `notes` against the file and finds it wrong has no
        # reason to believe the other four.
        "Cell colours, borders, italics and the file's own column widths are not shown; bold is.",
        # The grid's own trade, said out loud, RE-MEASURED 2026-08-28 because
        # both clauses of what this sentence used to say were false. It said
        # "Every column is the same width here, so a value wider than its
        # column is cut off on screen", on the theory that `table-layout:
        # fixed` clips a long value. It does not, because the same rule set
        # gives `table.office-grid` `width: max-content`: under a max-content
        # table the specified `width: 9rem` is a MINIMUM, and a column whose
        # content is wider is laid out at its content width. Measured in
        # Chromium with the shipped declarations and a 1,999-character cell in
        # column B of three: header widths [54, 144, 23476, 144] px, the long
        # `<td>` 23,476px wide with `scrollWidth == clientWidth` -- so the
        # columns are NOT all the same width and nothing is cut off. The
        # `overflow: hidden; text-overflow: ellipsis` pair on those cells is
        # dead for this purpose; what is actually true is that the grid grows
        # sideways instead, which is the thing a reader has to do something
        # about, and that the widths are this preview's and not the file's --
        # the sentence above already says the second half.
        #
        # It used to go on: "select a cell to read its value above the grid".
        # That half is an instruction about a control that does not exist
        # unless `office_preview.js` built it -- the readout bar is
        # deliberately not in this fragment, and `initGrid()` is deliberately
        # wrapped in a `try/catch` that degrades to the plain stack. So the
        # instruction moved into the bar's own placeholder ("Select a cell to
        # see its value."), where it cannot appear unless it works.
        "Columns here are a fixed width of this preview's own, widened to fit a longer value, "
        "so a wide sheet scrolls sideways rather than wrapping.",
        # Why the gutter skips numbers. Without this a reader who sees 1, 3, 4
        # concludes the preview dropped row 2 rather than that the file has no
        # such row.
        "Row numbers and column letters are the sheet's own addresses, so a gap in the numbers is a row "
        "the file left empty.",
        # "at full precision" earns its place: the KIND of a number format is
        # honoured (a percentage reads as a percentage) but the format code's
        # digit places are not, so a cell stored as 0.7758 under `0.0%` shows
        # 77.58% here and 77.6% in Excel. Found checking this note against a
        # real file. Without the clause the note is the almost-true kind --
        # a reader who reconciles the two columns concludes the wiki is
        # wrong about the number rather than fuller about it.
        "Currency and accounting formats show the stored number; dates, times, elapsed durations and "
        "percentages are converted, at full precision rather than the file's chosen digit places.",
        "A formula cell shows the value saved with the file, and is blank if the file saved none.",
    ]
    if (hidden := _hidden_note(any(listing.hidden_states[:_MAX_SHEETS]), sheets)) is not None:
        notes.insert(0, hidden)
    notes[:0] = _text_budget_notes(text, strings_capped, styles_capped)
    notes[:0] = _sheet_list_notes(listing)
    notes[:0] = _per_sheet_notes(sheets, drawn_only)
    if (media := _media_note(archive, "xl/media/")) is not None:
        notes.insert(0, media)
    return Preview(kind="spreadsheet", sheets=sheets, notes=notes)


# -- documents -----------------------------------------------------------------


def _own_runs(paragraph: ET.Element) -> Iterator[ET.Element]:
    """Every `w:r` this paragraph owns, in document order, stopping at a
    nested `<w:p>`.

    `paragraph.iter()` with a `name == "r"` filter is what this replaces, and
    the filter is still what makes `w:hyperlink` need no case of its own -- a
    run inside one is still this paragraph's. What `iter()` could not express
    is the one containment that is NOT ownership: a text box's
    `<w:txbxContent>` holds whole `<w:p>` elements, and those are paragraphs in
    their own right.

    `<w:ruby>` is the other one, and it is the document twin of the `<rPh>`
    exclusion `_si_text()` argues for on the spreadsheet half. A phonetic
    guide -- 윗주 달기 in Korean Word, furigana in Japanese Word -- is
    `<w:ruby><w:rt>READING</w:rt><w:rubyBase>TEXT</w:rubyBase></w:ruby>`, and
    both halves hold ordinary `<w:r>` elements. Walked whole, the READING
    comes out first and is concatenated into the running sentence: `漢字` with
    the reading `한자` read `한자漢字`, a word that is in no document, which is
    exactly the standard `_run_text()` keeps `<w:noBreakHyphen/>` for. Only
    `<w:rubyBase>` is descended into, so the base text is kept where it stands
    and the reading -- which Word draws in small type ABOVE it, or not at all,
    never inline -- is dropped.

    An explicit stack rather than recursion, because the depth is the file's
    to choose and a `RecursionError` out of an unauthenticated GET is the
    shape this module's backstop exists to stop being necessary.
    """
    stack = list(paragraph)[::-1]
    while stack:
        node = stack.pop()
        name = _local(node, _DOCUMENT_NS)
        if name == "p":
            continue
        if name == "r":
            yield node
            continue
        if name == "ruby":
            stack.extend(child for child in reversed(node) if _local(child, _DOCUMENT_NS) == "rubyBase")
            continue
        stack.extend(reversed(node))


def _paragraph_runs(paragraph: ET.Element, text_budget: _TextBudget | None = None) -> list[Run]:
    """Runs with their own `w:rPr` emphasis, in document order.

    Walked per `w:r` rather than with one `iter()` over `w:t`, because
    bold/italic live on the run, not on the text node -- and ElementTree has
    no parent pointers, so the only way to know which `w:rPr` governs a `w:t`
    is to descend from the run.

    `w:hyperlink` needs no case of its own: `iter()` reaches the runs inside
    it, so the link's TEXT is kept and its target is never resolved. That is
    not an omission -- a Word hyperlink target is an arbitrary attacker-chosen
    string, and `javascript:alert(document.domain)` in one is a working
    same-origin XSS in every converter that renders it as an anchor
    (reproduced against `mammoth`, which offers no option to turn it off). A
    preview that shows link text and not links is the version with no such
    hole in it, and `notes` says so rather than leaving a reader to wonder why
    a link is not clickable.

    A `<w:p>` NESTED inside this one is where the descent stops, and that is
    the other half of a doubling: a text box is `<w:pict><v:textbox>
    <w:txbxContent><w:p>`, so `iter()` reached the box's own paragraphs and
    concatenated their text into the middle of the surrounding sentence --
    `before BOXTEXT after` -- while `_document_blocks()` was ALSO emitting each
    of them as a block of its own, because every `<w:p>` end event closes. One
    of those two has to give, and it is this one: a nested paragraph is a
    paragraph, and it renders where `_document_blocks()` puts it.

    `text_budget` is the DOCUMENT's remaining characters (`_MAX_DOCUMENT_TEXT`),
    and the allowance below is the smaller of it and `_MAX_PARAGRAPH_TEXT`, so
    the run loop stops at whichever binds first and the text past it is never
    concatenated. `None` is for the callers that are not building the page --
    the outline reads blocks that were already charged.
    """
    runs: list[Run] = []
    allowance = _MAX_PARAGRAPH_TEXT if text_budget is None else min(_MAX_PARAGRAPH_TEXT, text_budget.left)
    budget = allowance
    for node in _own_runs(paragraph):
        if budget <= 0:
            # The bound in FRONT of the work, `_take()`'s shape applied to a
            # loop instead of to a generator: the remaining runs are never
            # visited, so their text is never concatenated and never allocated.
            # Marked with the same ellipsis `_clip()` uses, because a
            # truncation a reader cannot see is the failure this module's
            # notes policy exists to refuse.
            runs.append(Run(text="…"))
            if text_budget is not None and allowance < _MAX_PARAGRAPH_TEXT:
                # The DOCUMENT budget is what stopped this paragraph, and only
                # then is "more text than a preview shows" true. Reaching
                # exactly zero on the last run this paragraph had is not a cut.
                text_budget.exhausted = True
            break
        properties = node.find(f"{_DOCUMENT_NS}rPr")
        # `_toggle_on()` and not `is not None` -- see its docstring. `<w:b
        # w:val="0"/>` is the run that turns bold OFF against a bold style,
        # and reading presence emitted `<strong>` for exactly those runs.
        bold = properties is not None and _toggle_on(properties.find(f"{_DOCUMENT_NS}b"), f"{_DOCUMENT_NS}val")
        italic = properties is not None and _toggle_on(properties.find(f"{_DOCUMENT_NS}i"), f"{_DOCUMENT_NS}val")
        text = _run_text(node)
        if text:
            clipped = _clip(text)
            budget -= len(clipped)
            if text_budget is not None:
                text_budget.spend(len(clipped))
            runs.append(Run(text=clipped, bold=bold, italic=italic))
    return runs


def _run_text(node: ET.Element) -> str:
    """One `<w:r>`'s own text, from the members of `EG_RunInnerContent` this
    preview shows: `<w:t>`, `<w:br>`/`<w:cr>`, `<w:tab/>`, `<w:noBreakHyphen/>`.

    Its own function so the four branches -- and the arguments for two of them
    -- sit together rather than three levels inside a loop.
    """
    text = ""
    for child in node:
        child_name = _local(child, _DOCUMENT_NS)
        if child_name == "t":
            text += child.text or ""
        elif child_name in ("br", "cr"):
            # EVERY `<w:br>` is a line break here, `w:type="page"` included,
            # and the page break's own `w:type` is deliberately not read. A
            # page break has two effects in Word: it ends the line, and it
            # starts a new sheet. This preview draws no sheet boundary (see
            # `_read_document()`'s note), but the line break is not the
            # boundary -- it is text this file does contain.
            #
            # This branch briefly special-cased `"page"` and dropped it, which
            # traded a real defect for a worse one: Word writes Ctrl+Enter as
            # `<w:r><w:t>before</w:t></w:r><w:r><w:br w:type="page"/></w:r>
            # <w:r><w:t>after</w:t></w:r>`, and dropping the break rendered
            # `beforeafter` -- one word that appears nowhere in the document.
            # Inventing a word is worse than an extra newline. The real defect
            # that change was after is the one `_trim_runs()` closes below: a
            # break at the head of a paragraph put a leading `"\n"` in a
            # `pre-wrap` block, and a paragraph holding nothing else became a
            # phantom blank paragraph that burned one of `_MAX_BLOCKS`.
            text += "\n"
        elif child_name == "tab":
            text += "\t"
        elif child_name == "noBreakHyphen":
            # ECMA-376 17.3.3.18, what Word writes for Ctrl+Shift+Hyphen and
            # what several importers emit for U+2011. It is a VISIBLE hyphen in
            # Word, and dropping it is the same error the `<w:br>` argument
            # above refuses: the runs either side join into `email` for a
            # paragraph that reads `e-mail`, a word that appears nowhere in the
            # document. `<w:softHyphen/>` stays dropped -- that one is
            # invisible unless the line breaks there -- so the rule is per
            # element and not "keep everything".
            text += "-"
    return text


def _trim_runs(runs: list[Run]) -> list[Run]:
    """Drops the whitespace at the two ENDS of a paragraph, and with it any
    run that was only whitespace.

    Word's own blank line is an empty `<w:p>`, and `_paragraph_block()` has
    always dropped one. This is the same paragraph written the other three
    ways a real file writes it -- a `<w:br>` (a page break included), a run of
    spaces, a `<w:tab/>`, a non-breaking space -- and it has to be the same
    decision, for two reasons that are not aesthetic:

    * `.office-p`/`.office-quote`/`.office-list li` carry `white-space:
      pre-wrap`, so a leading or trailing `"\n"` is a BLANK LINE on the paper,
      and a paragraph that is nothing else is a blank paragraph that also
      spends one of `_MAX_BLOCKS`.
    * a HEADING whose text is only whitespace still got an outline row, and an
      outline row is an `<a href="#office-hN">` -- so it was a link with no
      accessible name inside a `navigation` landmark, and three of them were
      a whole pane of unnamed links. Dropping the block is what makes
      "every outline row names the heading it points at" true by construction
      rather than by a filter in `_outline()` that the two-heading threshold
      would then have to repeat.

    Only the ends: whitespace BETWEEN two runs is content, and this is the
    function that must not repeat the page-break mistake of deleting a
    separator the file contains.
    """
    start, end = 0, len(runs)
    while start < end and not runs[start].text.strip():
        start += 1
    while end > start and not runs[end - 1].text.strip():
        end -= 1
    trimmed = runs[start:end]
    if not trimmed:
        return []
    trimmed[0] = replace(trimmed[0], text=trimmed[0].text.lstrip())
    trimmed[-1] = replace(trimmed[-1], text=trimmed[-1].text.rstrip())
    return [run for run in trimmed if run.text]


def _numbering(numbering: ET.Element | None) -> ET.Element | None:
    """`<w:numPr>` if it applies numbering, `None` if it REMOVES it.

    `<w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr>` is not a list
    item. ECMA-376 §17.9.18: a `numId` of 0 means no numbering is applied, and
    it is the direct formatting Word writes to take one paragraph out of a
    list whose numbering it would otherwise inherit from its style -- an
    un-numbered note under the previous item. Nothing here read `<w:numId>` at
    all, so that paragraph became a second `<li>` and `_group_lists()` folded
    it into the neighbouring list, changing what the list contains.

    An ABSENT `<w:numId>` is not the same thing and stays a list item: the
    paragraph is then taking its numbering from its style, which is what a
    `<w:numPr>` carrying only `<w:ilvl>` means. Read through `_declared_count`
    so a `numId` of `"9" * 4400` is a bound and not a `ValueError`, with a
    default of -1: any value the pattern refuses is treated as numbering
    applied, which is the direction that shows a marker the file may not have
    rather than dropping one it does.
    """
    if numbering is None:
        return None
    identifier = numbering.find(f"{_DOCUMENT_NS}numId")
    if identifier is not None and _declared_count(identifier.get(f"{_DOCUMENT_NS}val"), -1) == 0:
        return None
    return numbering


def _list_level(numbering: ET.Element | None) -> int:
    """`<w:numPr><w:ilvl w:val>` -> 0..`_MAX_LIST_DEPTH`.

    Regex before `int()`, then a clamp, which is the shape every count this
    module reads out of a file goes through (`_ROW_REF_RE`, `_CELL_REF_RE`,
    the `w:gridSpan` clamp): `int()` alone accepts `999999999` and refuses
    only above CPython's 4,300-digit limit, and this number is what decides
    how many `<ul>` elements the macro opens. Anything that is not a real
    `ilvl` is level 0, which is the branch a list item without `<w:numPr>`
    already takes.
    """
    if numbering is None:
        return 0
    level = numbering.find(f"{_DOCUMENT_NS}ilvl")
    if level is None:
        return 0
    raw = level.get(f"{_DOCUMENT_NS}val") or ""
    return min(int(raw), _MAX_LIST_DEPTH) if _LIST_LEVEL_RE.fullmatch(raw) else 0


def _twips(element: ET.Element, name: str) -> int | None:
    """One twips attribute, refused by SHAPE and then by range. `None` = unusable.

    The regex is in front of `int()` for the reason `_ROW_REF_RE` and
    `_HEADING_STYLE_RE` are: a bare `int()` is not a bound.

    A negative value is unusable on EVERY axis, and this function used to take
    a `signed=` flag saying otherwise -- "a negative margin is Word saying the
    header sits inside the body area, so it is a margin of nothing" -- which
    described an effect it could not have. The flag's only callers were
    `w:top`/`w:bottom`, whose `ST_SignedTwipsMeasure` really does allow a
    negative, and the `0` they got went straight into `_margin_steps(0)`:
    `(0 + 180) // 360` is 0, `_MIN_MARGIN_STEPS` is 1, so it came back `None`
    and `_page_setup()` rejected the page -- the same rejection the unsigned
    path already produced. There is no paper here with a margin of nothing,
    so there is no branch to keep.
    """
    raw = element.get(f"{_DOCUMENT_NS}{name}")
    if raw is None or not _TWIPS_RE.fullmatch(raw):
        return None
    value = int(raw)
    if value < 0:
        return None
    return value


def _px(twips: int) -> int:
    """Twips -> CSS px at 96dpi. Exactly /15, rounded half up."""
    return (twips + _TWIPS_PER_PX // 2) // _TWIPS_PER_PX


def _margin_steps(twips: int) -> int | None:
    """A margin in twips -> quarter inches, or `None` outside what CSS has."""
    steps = (twips + _MARGIN_STEP_TWIPS // 2) // _MARGIN_STEP_TWIPS
    return steps if _MIN_MARGIN_STEPS <= steps <= _MAX_MARGIN_STEPS else None


def _page_setup(section: ET.Element) -> PageSetup | None:
    """`<w:sectPr>` -> a `PageSetup`, or `None` for this preview's own sheet.

    **Reject, never clamp.** A clamped margin is a third number that is
    neither the file's nor the preview's, and there is no note that can
    describe it truthfully. Anything this preview has no paper for falls back
    whole -- and `_read_document()` says which of the two the reader is
    looking at, because a fallback that is not reported makes the note a lie
    in exactly the case that matters.
    """
    size = section.find(f"{_DOCUMENT_NS}pgSz")
    margins = section.find(f"{_DOCUMENT_NS}pgMar")
    if size is None or margins is None:
        return None
    width, height = _twips(size, "w"), _twips(size, "h")
    if width is None or height is None:
        return None
    paper = next(
        (
            name
            for name, (paper_width, paper_height) in _PAPERS.items()
            if abs(paper_width - width) <= _PAPER_TOLERANCE_TWIPS
            and abs(paper_height - height) <= _PAPER_TOLERANCE_TWIPS
        ),
        None,
    )
    if paper is None:
        return None
    top, bottom = _twips(margins, "top"), _twips(margins, "bottom")
    left, right = _twips(margins, "left"), _twips(margins, "right")
    if top is None or bottom is None or left is None or right is None:
        return None
    # A BINDING GUTTER is extra space added on top of `w:left`/`w:right`
    # (ECMA-376 §17.6.11), on one edge only, so it does not disturb the pair
    # check below: `d_gutter.docx` and `d_nogutter.docx` differ by
    # `w:gutter="720"` alone and produced the same class and the same note.
    # This comment used to say gutters "land here, and are reported" at the
    # pair check, and they never did -- the sentence was about mirror margins,
    # whose inner and outer edges really are unequal. What it cost: Word's
    # measure for Letter with 1in margins and a half-inch gutter is
    # 12240 - 1440 - 1440 - 720 = 8640 twips = 576px, against the 816 - 2x96 =
    # 624px this preview lays out -- 8.3% wide, under a note telling the
    # reader the page is the file's own, and `paginate()` divides by it.
    # A gutter is asymmetric by construction and `office.css` has one
    # symmetric class per step, so it is the rejection this docstring means:
    # reject, never clamp, and `_read_document()` says which sheet the reader
    # is on. An ABSENT attribute is no gutter and is the ordinary case (both
    # `.docx` files in the vault carry `w:gutter="0"`); anything present that
    # is not zero -- including a value `_twips()` refuses -- falls back whole.
    if margins.get(f"{_DOCUMENT_NS}gutter") is not None and _twips(margins, "gutter") != 0:
        return None
    top_steps, bottom_steps = _margin_steps(top), _margin_steps(bottom)
    left_steps, right_steps = _margin_steps(left), _margin_steps(right)
    # One class carries one number, so a page whose two vertical margins are
    # different after rounding is a page this preview cannot draw -- and
    # picking one of them would invent the third number the paragraph above
    # refuses. Mirror margins land here, and are reported.
    if top_steps is None or top_steps != bottom_steps or left_steps is None or left_steps != right_steps:
        return None
    paper_width, paper_height = (_px(dimension) for dimension in _PAPERS[paper])
    # THE PAIR CHECK, on the quantized pixels, because those are the numbers
    # the stylesheet lays out with and a paginator divides by.
    if (
        paper_width - 2 * left_steps * _MARGIN_STEP_PX < _MIN_MEASURE_PX
        or paper_height - 2 * top_steps * _MARGIN_STEP_PX < _MIN_MEASURE_PX
    ):
        return None
    return PageSetup(paper=paper, margin_v=top_steps, margin_h=left_steps)


def _paragraph_block(paragraph: ET.Element, text_budget: _TextBudget) -> Block | None:
    runs = _trim_runs(_paragraph_runs(paragraph, text_budget))
    if not runs:
        # Word's blank line, in every shape a file writes it: an empty
        # `<w:p>`, a paragraph of spaces, a lone `<w:br>`/`<w:br w:type=
        # "page">`, a `<w:tab/>`. Dropped rather than rendered, and dropped
        # here rather than per style, so no branch below can forget: a
        # document written with a blank line between every paragraph would
        # otherwise double its own height in the modal, and a blank HEADING
        # would put an anchor with no accessible name in the outline pane.
        return None
    properties = paragraph.find(f"{_DOCUMENT_NS}pPr")
    style = ""
    numbering = None
    if properties is not None:
        style_element = properties.find(f"{_DOCUMENT_NS}pStyle")
        style = (style_element.get(f"{_DOCUMENT_NS}val") or "") if style_element is not None else ""
        numbering = _numbering(properties.find(f"{_DOCUMENT_NS}numPr"))
    lowered = style.lower()
    heading = _HEADING_STYLE_RE.fullmatch(lowered)
    if heading is not None:
        # Clamped to 1..6, which is the range `_macros.html` says it can rely
        # on when it maps a level to `h(level + 2)`: `Heading0` is a style name
        # a file may carry, and level 0 put an `h2` -- the dialog's own title
        # level -- inside the dialog.
        return Block(kind="heading", runs=runs, level=max(1, min(int(heading.group(1)), 6)))
    if lowered in _TITLE_STYLES:
        return Block(kind="title", runs=runs)
    if lowered in _SUBTITLE_STYLES:
        return Block(kind="subtitle", runs=runs)
    if lowered in _QUOTE_STYLES:
        return Block(kind="quote", runs=runs)
    if numbering is not None or _LIST_STYLE_RE.fullmatch(lowered) is not None:
        # `ordered` stays what it always was: a style name that says so. It
        # picks a MARKER, never a number -- see `_read_document()`'s note.
        return Block(kind="list-item", runs=runs, level=_list_level(numbering), ordered="number" in lowered)
    return Block(kind="paragraph", runs=runs)


def _holds_block(node: ET.Element) -> bool:
    """Whether anything BELOW `node` is a `<w:p>` or a `<w:tbl>`.

    The gate on `_cell_pieces()`' descent, and the reason it can descend at
    all: without it the loop would emit its `"\n"` separator for every
    `<w:rPr>` and `<w:tcPr>` it walked into and found nothing in.
    """
    return any(candidate is not node and _local(candidate, _DOCUMENT_NS) in ("p", "tbl") for candidate in node.iter())


def _cell_pieces(cell: ET.Element, grid: _Budget, depth: int = 0) -> Iterator[str]:
    """One `<w:tc>`'s text, run by run, with `"\n"` between its paragraphs.

    A generator so `_take()` can stop it: every piece it yields is a
    `Run.text`, which `_clip()` has already held to `_MAX_TEXT`, so the caller
    overshoots its bound by at most one run rather than by the whole cell.

    A NESTED `<w:tbl>` is text of this cell too, flattened into it. It used to
    be skipped outright, so the inner table's content was missing from the cell
    that holds it while `_close_table()` was rendering that table above the one
    it lives inside. Flattened rather than nested because `Block.rows` is
    `list[list[Cell]]` and has no room for a table in a cell -- the reader gets
    the text, in the cell, in the right order, and `notes` already says a
    preview drops structure. `depth` is the bound, in front of the work: a
    file chooses how deeply it nests, and `_MAX_TABLE_DEPTH` is what keeps the
    descent from being the file's decision.
    """
    first = True
    for child in cell:
        name = _local(child, _DOCUMENT_NS)
        if name == "p":
            pieces: Iterable[str] = (run.text for run in _paragraph_runs(child))
            if _holds_block(child):
                # A `<w:p>` nested inside this one -- a text box is
                # `<w:pict><v:textbox><w:txbxContent><w:p>` -- is where
                # `_own_runs()` deliberately stops, because in the BODY that
                # paragraph becomes a block of its own. Inside a cell there is
                # no such block: `_drop_inside()` gave it to the table and the
                # table only ever looked at direct children, so the box's text
                # was in neither place.
                pieces = chain(pieces, _cell_pieces(child, grid, depth))
        elif name == "tbl":
            if depth >= _MAX_TABLE_DEPTH:
                grid.depth_cut = True
                continue
            pieces = _nested_table_pieces(child, grid, depth)
        elif _local(child, _MC_NS) == "Fallback" or not _holds_block(child):
            # `<mc:Fallback>` is the second copy of what `<mc:Choice>` already
            # gave, dropped here for the reason `_close_element()` drops it in
            # the body; a child with no `<w:p>`/`<w:tbl>` under it holds
            # nothing this loop is looking for, and the test is what keeps the
            # `"\n"` separator from being emitted for a run that yields
            # nothing.
            continue
        else:
            # A `<w:p>` ONE LEVEL DOWN is still this cell's text, and it used
            # to be dropped twice over: `_drop_inside()` forgets every
            # DESCENDANT `<w:p>` of the closing table on the ground that the
            # table "read them myself", and this loop only ever looked at
            # DIRECT children. The wrappers that put one there are ordinary
            # cell content -- `<w:sdt><w:sdtContent>` (the content control
            # every Word form and template uses), `<w:customXml>`, a text box
            # -- and the same wrappers in the BODY render fine, so this was a
            # cell-specific hole rather than a policy. Measured: a 602-byte
            # `.docx` whose cell held `<w:sdt>` around one paragraph rendered
            # the cell's other text and not a character of that one, with the
            # unchanged four-sentence `notes`.
            pieces = _cell_pieces(child, grid, depth)
        if not first:
            yield "\n"
        first = False
        yield from pieces


def _nested_table_pieces(table: ET.Element, grid: _Budget, depth: int) -> Iterator[str]:
    """Every cell of a table nested inside a cell, in reading order.

    Flattened with the same `"\n"` separator `_cell_pieces()` puts between
    paragraphs, and lazy for the same reason: `_take()` stops it.
    """
    first = True
    for row in table:
        if _local(row, _DOCUMENT_NS) != "tr":
            continue
        for cell in row:
            if _local(cell, _DOCUMENT_NS) != "tc":
                continue
            if not first:
                yield "\n"
            first = False
            yield from _cell_pieces(cell, grid, depth + 1)


def _table_cell(cell: ET.Element, grid: _Budget, text_budget: _TextBudget) -> Cell:
    """One `<w:tc>` -> a `Cell`, charged against the document's text budget.

    `_take` and not `"\n".join(...)`: a cell shows `_MAX_TEXT` characters, and
    the join built every one the file put in it first. Same shape as
    `_outline()` and pre-dating it -- a single `<w:p>` in a cell is bounded
    only by `_MEMBER_BYTE_LIMIT`, so `_clip()` was clipping a 4 MiB string to
    2,000 characters. The limit is the smaller of `_MAX_TEXT` and what the
    DOCUMENT has left, so the characters past the second budget are not
    concatenated either.

    `_take()` alone is not the bound, and this is the half that is easy to get
    wrong: it OVERSHOOTS by one piece by construction, so a limit of zero
    still returns a whole `Run.text` and `_MAX_TABLE_CELLS` cells still emit
    `_MAX_TABLE_CELLS` x `_MAX_TEXT` characters. `_TextBudget.take()` is what
    cuts the result to what is left -- the identical call the grid makes per
    cell, ellipsis and `exhausted` included.
    """
    raw = _take(_cell_pieces(cell, grid), min(_MAX_TEXT, text_budget.left))
    return Cell(text=text_budget.take(_clip(raw.strip())), colspan=_grid_span(cell))


def _table_rows(table: ET.Element) -> Iterator[ET.Element]:
    """Every `<w:tr>` of one `<w:tbl>`, through `_TABLE_WRAPPERS`."""
    for child in table:
        name = _local(child, _DOCUMENT_NS)
        if name == "tr":
            yield child
        elif name in _TABLE_WRAPPERS:
            yield from _table_rows(child)


def _row_cells(row: ET.Element) -> Iterator[ET.Element]:
    """Every `<w:tc>` of one `<w:tr>`, through `_TABLE_WRAPPERS`."""
    for child in row:
        name = _local(child, _DOCUMENT_NS)
        if name == "tc":
            yield child
        elif name in _TABLE_WRAPPERS:
            yield from _row_cells(child)


def _table_block(table: ET.Element, grid: _Budget, text_budget: _TextBudget) -> Block | None:
    """One `<w:tbl>` -> a `table` block, against the DOCUMENT's two budgets.

    `grid` is `_MAX_TABLE_CELLS` shared by every table in the document and
    `text_budget` is `_MAX_DOCUMENT_TEXT` shared with every paragraph: both
    were per-table/per-cell only, and `_MAX_BLOCKS` allows 400 tables, so the
    products (`blocks x rows x cells` and `cells x _MAX_TEXT`) were quantities
    nothing counted. See both constants for the measurements.

    `_MAX_TABLE_ROWS` caps the rows and `_MAX_COLUMNS` caps the cells IN one
    row -- that second one is what `<w:gridSpan>`'s clamp does not do, and it
    had no ceiling at all until 100 rows of 4,000 `<w:tc/>` emitted 400,000
    `<td>` out of a **4,863-byte** attachment (re-measured 2026-08-27 against
    the suite's own `_docx()` builder; the comment here said 4,608 for one
    round) with `notes` reporting the document shown whole. A Word table wider
    than the widest sheet this preview draws is not a table a reader is
    reading; `grid` is the same argument for the document as a whole.
    """
    rows: list[list[Cell]] = []
    for row in _table_rows(table):
        if len(rows) >= _MAX_TABLE_ROWS:
            grid.rows_cut = True
            break
        cells: list[Cell] = []
        for cell in _row_cells(row):
            if len(cells) >= _MAX_COLUMNS:
                grid.columns_cut = True
                break
            if grid.left <= 0:
                grid.overflowed = True
                break
            grid.left -= 1
            cells.append(_table_cell(cell, grid, text_budget))
        if cells:
            rows.append(cells)
        if grid.overflowed:
            break
    return Block(kind="table", rows=rows) if rows else None


def _grid_span(cell: ET.Element) -> int:
    """`<w:tcPr><w:gridSpan w:val>` -> a `colspan`, clamped to `_MAX_COLUMNS`.

    The same refusal `_row_number()` and `_CELL_REF_RE` make: a count the FILE
    declares, emitted straight into an attribute. `int()` alone let
    `<w:gridSpan w:val="9"*300/>` put a 300-digit `colspan` in the fragment
    (measured) -- an `int`, so not an injection, but not a column count
    either, and HTML clamps it to 1000 anyway.
    """
    properties = cell.find(f"{_DOCUMENT_NS}tcPr")
    span = properties.find(f"{_DOCUMENT_NS}gridSpan") if properties is not None else None
    if span is None:
        return 1
    try:
        return min(max(1, int(span.get(f"{_DOCUMENT_NS}val") or "1")), _MAX_COLUMNS)
    except ValueError:
        return 1


def _drop_inside(
    container: ET.Element,
    pending: list[tuple[ET.Element, Block, int]],
    sections: _Sections,
    text_budget: _TextBudget,
) -> None:
    """Forgets every held block -- and every offered section -- whose element
    lives inside `container`.

    End events arrive innermost-first, so everything a container owns is
    reported before the container is. `pending` is where those sit until their
    owner arrives and says "these are mine, I read them myself".

    Both element kinds `pending` can hold are checked, and the table one is
    what a nested table needed: filtering paragraphs alone, the INNER table's
    close reported the OUTER cell's paragraphs as "body paragraphs that closed
    while it was open" and hoisted them to the top level, where
    `_table_block(outer)` then read the same `<w:p>` children again -- the
    text twice, the inner table rendered ABOVE the table it lives inside.

    The section list is filtered by the SAME id set, in the same pass, because
    it is the same question asked about a different held thing -- see
    `_Sections`, and note that building the set twice would double the cost
    this walk already pays for the block half.

    **What a container owns is a contiguous SUFFIX of `pending`**, which is
    what makes this affordable per `<w:tc>` rather than only per `<w:tbl>`.
    Entries are appended in close order and nothing inside the container can
    have closed before it opened, so the entries to forget are the trailing
    ones -- and the cost is the number forgotten, not `len(pending)`. Rebuilding
    the whole list instead is fine once per table and quadratic once per cell,
    which is the call `_close_element()` now also makes.
    """
    if not len(container):
        # An empty container owns nothing, and this is the hot path: a wide
        # table is hundreds of thousands of `<w:tc/>`, each of which now asks
        # this question as it closes.
        return
    inside = {id(node) for node in container.iter(f"{_DOCUMENT_NS}p")}
    inside |= {id(node) for node in container.iter(f"{_DOCUMENT_NS}tbl")}
    inside.discard(id(container))
    keep = len(pending)
    while keep and id(pending[keep - 1][0]) in inside:
        keep -= 1
    # What a forgotten block was charged goes back: the container either
    # re-reads those characters itself (a `<w:tc>`, and a `<w:tbl>` reading a
    # table nested in one of its cells) or drops them for good (`<mc:Fallback>`
    # is `<mc:Choice>`'s second copy). Either way the fragment holds them at
    # most once, so the budget must too -- see `_TextBudget.refund`.
    for _element, _block, spent in pending[keep:]:
        text_budget.refund(spent)
    del pending[keep:]
    sections.drop(inside)


def _trim_row(row: ET.Element, table: ET.Element | None, grid: _Budget) -> int:
    """Frees the `<w:tc>` elements past `_MAX_COLUMNS` the moment their row closes.

    Returns how many elements that freed, which is what `_document_blocks()`
    subtracts from the standing count `_MAX_DOCUMENT_ELEMENTS` bounds.

    `_table_block()` reads the first `_MAX_COLUMNS` cells of a row and ignores
    the rest, but the rest were still PARSED and still held for the whole walk
    -- the read cost bounded only by `_MEMBER_BYTE_LIMIT`, which is the third
    shape of this module's bug class (the bound applied after its cost is
    paid). Measured: 100 rows of 4,000 empty `<w:tc/>` -- a 4,863-byte
    attachment, 2,801,506 bytes of `word/document.xml` -- peaked at
    **32,956,408 bytes** of traced heap to emit 4,000 `<td>`, and at
    **5,364,098** with this.

    This used to be skipped outright whenever any surplus cell contained a
    `<w:p>` or a `<w:tbl>`, on the ground that deleting such a cell would
    ORPHAN it into a top-level block -- `_drop_inside()` finds a held block by
    walking the closing `<w:tbl>`, and an element detached from that tree is
    not found. The reason was real and the bypass made the guard decorative,
    because a Word cell ALWAYS holds a `<w:p>` (it is the required content of
    `CT_Tc`; both `.docx` files in the vault have one in every cell and no
    self-closing `<w:tc/>` at all). So the free never fired on a file Word
    wrote, and one 122-byte paragraph in the last cell of each row turned it
    off for a file anything else wrote: measured, the same 100 x 4,000 table
    went back to **33,014,550 bytes** of traced heap, the number this
    docstring credits to the unfixed code.

    What closed it is that nothing inside a `<w:tc>` is held any more:
    `_close_element()` calls `_drop_inside()` on the cell itself, so by the
    time its row ends there is no pending entry left to orphan and the delete
    is unconditional.

    This runs at `</w:tr>` and therefore cannot bound ONE row: a single row of
    200,000 `<w:tc/>` is a 2,550-byte attachment and was 17,885,670 bytes of
    heap. That half is `_MAX_DOCUMENT_ELEMENTS`', which is checked per chunk
    and does not wait for anything to close -- 4,376,710 bytes now, re-measured
    on the same file on 2026-08-28.
    """
    freed = 0
    kept = 0
    for index, child in enumerate(row):
        if _local(child, _DOCUMENT_NS) != "tc":
            continue
        kept += 1
        if kept > _MAX_COLUMNS:
            # Said out loud here and not only in `_table_block()`, which never
            # sees these cells again: the row reaches it already trimmed, so
            # its own `len(cells) >= _MAX_COLUMNS` break cannot fire and the
            # note would go missing exactly where the cut is biggest.
            grid.columns_cut = True
            freed = sum(1 for node in row[index:] for _descendant in node.iter())
            del row[index:]
            break
    if table is None or _local(table, _DOCUMENT_NS) != "tbl":
        return freed
    # And the ROW's own contents, when its table already holds every row
    # `_table_block()` will draw: the same argument one axis up. A 300 x 40
    # table is 48,301 elements and 200 of its rows are ones nothing will ever
    # read -- measured, 7,389,718 bytes of traced heap out of a 2,730-byte
    # attachment, against 4,789,074 with this (re-measured 2026-08-28).
    #
    # `clear()` and not a `remove()`, because the surplus row's POSITION is not
    # knowable here: `feed()` parses a whole chunk before `drain_pairs()` hands
    # any of it back, so the table already holds rows this walk has not reached
    # and `table[-1]` is one of those. What is left behind is an empty `<w:tr>`,
    # which `_table_block()` skips (`if cells:`) and never reaches anyway.
    #
    # **In the unit `_table_block()` counts, which is rows that PRODUCE a
    # cell.** This counted every `<w:tr>` that closed, and `_table_block()`
    # appends `if cells:` only -- so every row shape that is legal and
    # cell-less to this reader (`<w:tr/>`, a row carrying only `<w:trPr>`)
    # spent one of the 100 here and nothing there, and the clear then
    # destroyed real content rows behind them: 50 `<w:tr/>` in front of 100
    # one-cell rows rendered 50 of them, out of a 969-byte attachment, under
    # a note reading "A table longer than 100 rows shows its first 100" --
    # false in both halves. That is this module's own named bug class (the
    # budget counts a different unit than the output emits), introduced by
    # the fix below it.
    if not any(True for _cell in _row_cells(row)):
        return freed
    seen = grid.rows_seen.get(id(table), 0) + 1
    grid.rows_seen[id(table)] = seen
    if seen > _MAX_TABLE_ROWS:
        grid.rows_cut = True
        freed += sum(1 for _node in row.iter()) - 1
        row.clear()
    return freed


def _close_table(
    table: ET.Element,
    pending: list[tuple[ET.Element, Block, int]],
    sections: _Sections,
    grid: _Budget,
    text_budget: _TextBudget,
) -> None:
    """Reconciles the blocks held over a closing `<w:tbl>`, then holds it too.

    HELD rather than appended straight to `blocks`, which is the difference a
    nested table turns on: a table that is itself inside another table has to
    stay reachable so the outer one can drop it when it closes. The whole of
    `pending` is flushed in document order when the walk ends.
    """
    _drop_inside(table, pending, sections, text_budget)
    before = text_budget.left
    block = _table_block(table, grid, text_budget)
    if block is not None:
        pending.append((table, block, before - text_budget.left))


@dataclass(frozen=True)
class _Walk:
    """What one pass over `word/document.xml` learned. Five fields, not four:
    `varies` used to be computed by `_read_document()` from `sections > 1`,
    which is a count and not an observation -- see `_MAX_SECTIONS_COMPARED`.
    Indexable so `_document_blocks(...)[0]` still means the blocks.

    `stopped` is a REASON and not a flag, because three different caps end this
    walk and `_document_notes()` has to say which: it was one `bool` for one
    round and the sentence it printed named the paragraph cap, so a five-
    paragraph document whose `word/document.xml` passed `_MEMBER_BYTE_LIMIT`
    was told on screen that it "is longer than 400 paragraphs". The
    spreadsheet half split exactly these apart already (`Sheet.truncated` vs
    `Sheet.capped`)."""

    blocks: list[Block]
    stopped: str
    page: PageSetup | None
    sections: int
    varies: bool
    #: Whether `_MAX_DOCUMENT_TEXT` cut a paragraph or a table cell. Carried
    #: here for the same reason `_TextBudget.exhausted` reaches
    #: `_read_spreadsheet()`: a truncation a reader cannot see is the failure
    #: this module's notes policy exists to refuse.
    text_cut: bool = False
    #: And the three per-table refusals, for the same reason -- see `_Budget`.
    rows_cut: bool = False
    columns_cut: bool = False
    depth_cut: bool = False

    def __getitem__(self, index: int):
        return (self.blocks, self.stopped, self.page, self.sections, self.varies)[index]


class _Sections:
    """The document's LIVE sections, as the walk meets them.

    A class rather than four locals because the rule it enforces is not "count
    `<w:sectPr>` elements": `offer()` takes an OWNER -- a `<w:body>` or a
    `<w:p>`, the only two elements a section may hang from -- and walks down to
    it by direct children only. A `<w:sectPr>` buried in a `<w:sectPrChange>`,
    which is the setup the author REPLACED, is a `<w:sectPr>` that no owner
    will offer; so is one buried in a `<w:pPrChange>`'s own `<w:pPr>`, which is
    the same revision record one level up and is why the owner is the
    paragraph rather than its properties. `find()` looks at direct children
    only, which is exactly the containment this rule is about.

    **And a section is only live where the PARAGRAPH is body flow**, which the
    containment rule above says nothing about: it is a statement about the
    schema, and the schema lets a `<w:p>` sit inside a `<w:tc>`, inside a
    `<w:txbxContent>` or inside an `<mc:Fallback>` -- the copy this same walk
    discards as the duplicate of `<mc:Choice>`. Word starts no section at any
    of the three, and end events arrive innermost-first, so such a paragraph's
    `<w:sectPr>` was offered FIRST and won: measured, a 452-byte `.docx` whose
    body section is Letter/1in and whose `<mc:Fallback>` text box carries
    A4-landscape/0.5in rendered `office-pg-a4-land office-pmv-2 office-pmh-2`
    under "The page size is the file's own", from the copy this reader refuses
    to render -- and, with the impostor's setup identical to the body's, a
    single-section document was told it "is divided into several sections".
    Same false-fact-on-screen as the two revision-record rounds, through a
    third door.

    So an offer from a paragraph is HELD, not banked, and `drop()` -- fed by
    `_drop_inside()`'s own id set, and by `<w:txbxContent>` -- forgets the ones
    a container claims. `close()` banks the survivors in document order, which
    is the order their owners' end events arrived, so "the FIRST live section
    wins" still means section 1's own. What holding them costs is measured on
    the worst shape `_MAX_SECTIONS_COMPARED` already names (28,000 sections in
    a 16,642-byte attachment): 0.676 s and 39.7 MB of traced heap against
    0.683 s and 37.6 MB banking each one as it arrived -- one dict entry per
    offer, and no extra `_page_setup()` call, since that bound is spent in
    `close()` exactly as it was here.

    State, not a pass over the tree, because the walk never holds the tree.
    """

    def __init__(self) -> None:
        self.count = 0
        self.page: PageSetup | None = None
        self.varies = False
        self._compared = 0
        #: `id(owner) -> <w:sectPr>`, in document order. A dict and not a list
        #: so `drop()` costs the size of the set a container already built
        #: rather than the number of offers held -- a file may declare 28,000
        #: sections (measured, in 16,707 bytes) and close 400 tables.
        self._offered: dict[int, ET.Element] = {}

    def offer(self, owner: ET.Element) -> None:
        """One `<w:body>` or one `<w:p>` -- see `_SECTION_OWNERS`.

        A `<w:body>` holds its section directly; a paragraph holds it under its
        own `<w:pPr>`, so that is two `find()` hops and both are DIRECT-CHILD
        hops. That is the whole containment rule: `<w:pPrChange>` is a child of
        `<w:pPr>` and never a child of `<w:p>`, so the revision copy of a
        paragraph's properties -- and any `<w:sectPr>` inside it -- is
        unreachable from here.
        """
        holder = owner if _local(owner, _DOCUMENT_NS) == "body" else owner.find(f"{_DOCUMENT_NS}pPr")
        if holder is None:
            return
        section = holder.find(f"{_DOCUMENT_NS}sectPr")
        if section is None:
            return
        self._offered[id(owner)] = section

    def drop(self, inside: set[int]) -> None:
        """Forgets every offer whose OWNER is one of `inside`."""
        for owner in inside.intersection(self._offered):
            del self._offered[owner]

    def drop_inside(self, container: ET.Element) -> None:
        """The same, for a container `_drop_inside()` is not called for.

        `<w:txbxContent>` holds real `<w:p>` elements that this preview DOES
        render as blocks -- so it is not a `_drop_inside()` container -- and
        Word still starts no section in a text box.
        """
        if self._offered:
            self.drop({id(node) for node in container.iter(f"{_DOCUMENT_NS}p")})

    def close(self) -> None:
        """Banks the offers no container claimed, in document order."""
        for section in self._offered.values():
            self.count += 1
            if self.count == 1:
                # A first section this preview cannot draw must not be silently
                # replaced by the second one's paper, so the guard is the count
                # and not `self.page is None`.
                self.page = _page_setup(section)
            elif not self.varies and self._compared < _MAX_SECTIONS_COMPARED:
                # OBSERVED, never counted -- see `_MAX_SECTIONS_COMPARED`.
                self._compared += 1
                self.varies = _page_setup(section) != self.page
        self._offered = {}

    def walk(self, blocks: list[Block], grid: _Budget, *, stopped: str, text_cut: bool = False) -> _Walk:
        self.close()
        return _Walk(
            blocks,
            stopped,
            self.page,
            self.count,
            self.varies,
            text_cut,
            grid.rows_cut,
            grid.columns_cut,
            grid.depth_cut,
        )


def _close_element(
    element: ET.Element,
    parent: ET.Element | None,
    pending: list[tuple[ET.Element, Block, int]],
    sections: _Sections,
    grid: _Budget,
    text_budget: _TextBudget,
) -> int:
    """One element that has just closed, dispatched. Six kinds matter.

    Returns how many elements it FREED, for `_MAX_DOCUMENT_ELEMENTS`: only
    `_trim_row()` frees any, and a wide table is where nearly all of them are.

    A `<w:body>`/`<w:p>` may OWN a section; a `<w:p>` may be a block; a
    `<w:tc>` claims everything in it the moment it closes; a `<w:tr>` frees
    the cells no table will draw; a `<w:tbl>` is a block and reconciles what
    it contains; an `<mc:Fallback>` is the second copy of whatever
    `<mc:Choice>` already contributed and drops it the same way; a
    `<w:txbxContent>` is body text this preview renders but is NOT body flow
    for a section. Everything else is a container this reader does not read.

    **The `<w:tc>` arm is what keeps a table's own paragraphs out of the block
    cap**, and its absence dissolved ordinary tables. `pending` held every
    `<w:p>` a table contains until the `</w:tbl>` that claims them, and
    `_document_blocks()` tests `len(blocks) + len(pending) > _MAX_BLOCKS`
    after every element -- so a table with more than 400 cell paragraphs
    tripped the cap BEFORE its own close, and the return path hoisted exactly
    what `_drop_inside()` exists to prevent: measured, a 51 x 8 table in a
    1,738-byte `.docx` came out as 400 loose paragraphs in one column, no
    `<table>` at all, `_table_block()` never called, and everything after the
    table unread -- under "This document is longer than 400 paragraphs", which
    describes a different document. A cell's paragraphs were never going to be
    blocks (`_table_block()` re-reads them off the tree through
    `_cell_pieces()`), so the cell claims them as soon as it closes and the
    cap counts the blocks the fragment will actually hold.
    """
    name = _local(element, _DOCUMENT_NS)
    if name in _SECTION_OWNERS:
        sections.offer(element)
    if name == "p":
        before = text_budget.left
        block = _paragraph_block(element, text_budget)
        if block is not None:
            pending.append((element, block, before - text_budget.left))
        else:
            # A blank line `_trim_runs()` dropped still charged for whatever
            # whitespace runs it built.
            text_budget.refund(before - text_budget.left)
    elif name == "tc":
        _drop_inside(element, pending, sections, text_budget)
    elif name == "tr":
        return _trim_row(element, parent, grid)
    elif name == "tbl":
        _close_table(element, pending, sections, grid, text_budget)
    elif name == "txbxContent":
        sections.drop_inside(element)
    elif _local(element, _MC_NS) == "Fallback":
        _drop_inside(element, pending, sections, text_budget)
    return 0


def _stop_walk(
    part: _XmlPart,
    blocks: list[Block],
    pending: list[tuple[ET.Element, Block, int]],
    sections: _Sections,
    grid: _Budget,
    text_budget: _TextBudget,
    reason: str,
) -> _Walk:
    """Every cap's return, so the flush below cannot be forgotten by one.

    **A cap that lands INSIDE a block emits that block anyway.** Every stop
    here is a cap this reader hit, and the element it hit it inside has not
    closed -- so the whole of it was dropped, which for a document that is
    one big table is the entire preview: a 5,000-row table is 36,423 bytes,
    passes `_MEMBER_BYTE_LIMIT` before its `</w:tbl>` arrives, and answered
    "No readable text could be found in this document" about a file made of
    nothing but text. The outermost `<w:p>`/`<w:tbl>` still open is read
    with what it has -- the rows past `_MAX_TABLE_ROWS` were never going to
    be drawn anyway -- and it goes last, because a stop is where the
    document ends and nothing after it was read.
    """
    for element in part.open_elements():
        name = _local(element, _DOCUMENT_NS)
        if name == "tbl":
            _close_table(element, pending, sections, grid, text_budget)
            break
        if name == "p":
            before = text_budget.left
            block = _paragraph_block(element, text_budget)
            if block is not None:
                pending.append((element, block, before - text_budget.left))
            break
    blocks.extend(block for _paragraph, block, _spent in pending)
    return sections.walk(blocks, grid, stopped=reason, text_cut=text_budget.exhausted)


def _document_blocks(handle) -> _Walk:
    """Walks `word/document.xml` into blocks, stopping at the first cap it hits.

    Six things are load-bearing here, and the last three are the page setup:

    - **It stops FEEDING the parser**, not just collecting. A 400,000-paragraph
      `.docx` compresses to 79,933 bytes; parsing it whole and applying the cap
      afterwards costs ~1 GB in the one process that serves the wiki (measured
      -- `mammoth` on that same file: 7,964 ms and 979 MB of heap).
    - **`pending` is local.** End-events arrive innermost-first, so every
      paragraph INSIDE a table is reported before the `w:tbl` that owns it;
      they are held and reconciled when the table closes. Remembering that in
      module state instead would be shared across concurrent readers, since
      this route runs on FastAPI's threadpool.
    - **The cap is tested after EVERY element, not once per 64 KiB chunk.**
      That is not tidiness: with the test at the end of a chunk, a document
      that hits `_MAX_BLOCKS` mid-chunk went on draining the rest of that
      chunk, so whether it reached the body-level `<w:sectPr>` at the end of
      the part depended on where a read boundary happened to fall. Measured:
      two 450-paragraph A4 documents, both truncated to 400 blocks, gave
      `office-pg-a4 ...` at 17,225 bytes of `word/document.xml` and `""` at
      332,225 -- a cap deciding a paper size, keyed on how well the file
      happened to compress. Per-element, the rule is the one stated below and
      nothing else.
    - **Six caps stop it, and each one is a different sentence to a reader.**
      `_MAX_BLOCKS` counts paragraphs, `_MEMBER_BYTE_LIMIT` counts bytes read,
      and the pair `tables`/`_MAX_TABLE_CELLS` counts what the document's
      TABLES cost -- `tables` monotonically, because `len(pending)` is not:
      `_close_table()` holds its table there and an outer table's
      `_drop_inside()` takes it back, so a chain of nested tables oscillated
      0 -> 1 and the block cap never fired. `_Walk.stopped` carries which,
      because one flag printed the paragraph sentence for all of them.
      The last two, `_MAX_DOCUMENT_ELEMENTS` and `_MAX_ELEMENT_DEPTH`, count
      what the PARSE built rather than what this walk collected, and every one
      of the first four is blind to a document made of something else: a
      `<w:sectPr>`-only paragraph is no block, a nesting chain closes nothing
      until it ends, and a run is neither. See those constants for the three
      attachments -- 16,653, 16,062 and 9,458 bytes -- that were shown whole
      at 39.6 MB, 46.9 MB and 72.3 MB of heap.
    - **A `<w:sectPr>` is a section only where a section may legally live:
      as a child of `<w:body>` or under a paragraph's own `<w:pPr>`.** This is a rule about the
      OWNER, not about the element, and it has to be, because `<w:sectPr>`
      nests: `<w:sectPrChange>` -- what Word writes with Track Changes on --
      legally contains a whole `<w:sectPr>` holding the setup the author
      REPLACED. End events arrive innermost-first, so a walk that took the
      first `<w:sectPr>` it drained took the REVOKED one: measured, a document
      whose live setup is A4 landscape with a `<w:sectPrChange>` carrying the
      old Letter setup rendered `office-pg-letter office-pmv-4 office-pmh-4`
      -- the wrong paper, the wrong measure and therefore a wrong page count,
      under a note saying "The page size is the file's own". Reading the
      owner's own `find()` instead cannot see a revision copy at all, at the
      cost of one `find()` per `<w:pPr>` -- 5.6 ms over 28,000 of them, on a
      256.1 ms parse. `_Sections` is where that rule lives.
      **The owner is the `<w:p>`, not its `<w:pPr>`**, and for one round it was
      the `<w:pPr>`, which is the identical defeat one level up: `<w:pPrChange>`
      is the paragraph-properties revision record and legally contains a whole
      `<w:pPr>`, so a `<w:sectPr>` placed in THAT was offered by an element
      whose local name really is `pPr`, drained first (innermost-first again)
      and won. Measured: a document whose live setup is A4 landscape rendered
      `office-pg-letter office-pmv-4 office-pmh-4` from the revoked copy.
    - **The FIRST live section wins.** Word stores every section's setup but
      the last on that section's last paragraph, and the last one as the final
      child of `<w:body>`, so first-wins is section 1's own -- and, unlike
      last-wins, it does not change when the walk stops early. The cost is
      stated rather than hidden: the body-level `<w:sectPr>` of a
      single-section document is the LAST child of `<w:body>`, so a document
      truncated before the parser reaches that element falls back to this
      preview's sheet. It already carries "only the beginning is shown", and
      `_read_document()` puts the geometry note beside it.
    """
    blocks: list[Block] = []
    pending: list[tuple[ET.Element, Block, int]] = []
    consumed = 0
    tables = 0
    elements = 0
    sections = _Sections()
    grid = _Budget(_MAX_TABLE_CELLS)
    text_budget = _TextBudget(_MAX_DOCUMENT_TEXT)

    with handle:
        part = _XmlPart(track_depth=True)
        while True:
            chunk = _next_chunk(handle)
            if not chunk:
                break
            consumed += len(chunk)
            part.feed(chunk)
            drained = part.drain_pairs()
            elements += len(drained)
            for element, parent in drained:
                elements -= _close_element(element, parent, pending, sections, grid, text_budget)
                if _local(element, _DOCUMENT_NS) == "tbl":
                    tables += 1
                # PAST the cap, not AT it. `>=` fired on the element that
                # brought the count TO `_MAX_BLOCKS`, so a document of exactly
                # 400 paragraphs was shown whole and told "This document is
                # longer than 400 paragraphs; only the beginning is shown" --
                # both halves false -- and, worse, the walk returned on its
                # last paragraph and so never drained the body-level
                # `<w:sectPr>` that is the next element along, losing a page
                # setup that was fully readable. The same off-by-one
                # `Sheet.truncated` was split out to fix, on the other half of
                # this module: the ARRIVAL of a block this reader will not
                # render is what makes the note true.
                if len(blocks) + len(pending) > _MAX_BLOCKS:
                    return _stop_walk(part, blocks, pending, sections, grid, text_budget, "blocks")
                # `tables` is MONOTONIC and `len(pending)` is not, which is the
                # whole of this clause. A `<w:tbl>` that closes is a block this
                # walk produced; when it is itself inside another table, the
                # outer one's `_drop_inside()` takes it back and appends
                # itself, so `len(blocks) + len(pending)` oscillated 0 -> 1 for
                # a chain of tables nested one inside the next and the block
                # cap never fired at all. Measured on this branch: 16,000
                # levels is a 1,872-byte attachment and 78 s of one
                # unauthenticated GET, because `_drop_inside()` re-walks the
                # closing table's whole subtree and the depth is quadratic in
                # it; `_MEMBER_BYTE_LIMIT` allows ~102,000 levels in ~10 KB.
                if tables > _MAX_BLOCKS or grid.overflowed:
                    # Two caps, two sentences: `_stopped_note()` cannot tell a
                    # reader "more cells than a preview draws" about a file
                    # whose tables hold one cell each and are nested 16,000
                    # deep.
                    return _stop_walk(
                        part, blocks, pending, sections, grid, text_budget, "cells" if grid.overflowed else "tables"
                    )
            # The three per-CHUNK caps, and the two new ones bound what the
            # parse BUILT rather than what it collected -- see
            # `_MAX_DOCUMENT_ELEMENTS`. Every cap above this line counts an
            # element kind (`_MAX_BLOCKS` paragraphs, `_MAX_TABLE_CELLS`
            # cells, `tables`), so a document that holds none of them meets
            # none of them: 28,000 sections and 90,000 `<w:tbl>` levels were
            # both shown whole, at 39.6 MB and 72.3 MB of heap out of 16 KB
            # and 9 KB.
            if consumed > _MEMBER_BYTE_LIMIT:
                return _stop_walk(part, blocks, pending, sections, grid, text_budget, "bytes")
            if elements > _MAX_DOCUMENT_ELEMENTS:
                return _stop_walk(part, blocks, pending, sections, grid, text_budget, "elements")
            if part.max_depth > _MAX_ELEMENT_DEPTH:
                return _stop_walk(part, blocks, pending, sections, grid, text_budget, "depth")
    blocks.extend(block for _paragraph, block, _spent in pending)
    return sections.walk(blocks, grid, stopped="", text_cut=text_budget.exhausted)


def _list_tree(items: list[Block]) -> list[Item]:
    """A run of `list-item` blocks -> a real tree, descending at most one level.

    **The descend-one rule is the bound**, and it is a different bound from
    `_MAX_LIST_DEPTH`. Clamping `ilvl` to 8 says how deep one item may claim
    to be; it does not say what a *sequence* of items costs. A file that
    alternates `ilvl` 0 and 8 opens and closes eight wrappers per item, so the
    emitted element count becomes `2 x depth x items` instead of `2 x items`.
    Attaching an item at most one level below its parent makes the wrapper
    count at most one per item by construction: measured on a 380-item
    0-then-8 fixture, the tree comes out 2 deep with 191 wrappers for 385
    items, and the fragment is SMALLER than the flat `<div>` rendering it
    replaces (13,925 bytes against 15,902).

    Note what `min()` also buys: `block.level` is only ever an INDEX into a
    stack this code built, never a count to loop over. A version that opened
    filler wrappers up to the depth the file asked for would loop 999,999,999
    times on one attribute -- which is why `_list_level()`'s regex and this
    line are two independent guards over the same number, and why removing
    either one alone still fails a test in under a second.
    """
    root: list[Item] = []
    #: `stack[d]` is the item currently open at depth `d`.
    stack: list[Item] = []
    for block in items:
        depth = min(block.level, len(stack))
        del stack[depth:]
        node = Item(runs=block.runs, ordered=block.ordered)
        (stack[-1].children if stack else root).append(node)
        stack.append(node)
    return root


def _group_lists(blocks: list[Block]) -> list[Block]:
    """Folds each consecutive run of `list-item` blocks into one `list` block.

    **This runs AFTER `del blocks[_MAX_BLOCKS:]`, and the order is the whole
    of the cap.** `_document_blocks()` counts one paragraph as one block, so a
    100,000-item list is 100,000 blocks and the cap bites at 400. Group first
    and that same document is ONE block, the cap stops binding entirely, and
    nothing notices -- the notes would go on saying the document was shown
    whole. This module has had a run of exactly that bug ("the budget's unit
    is not the output's unit"); grouping is where the next one would be.
    """
    grouped: list[Block] = []
    run: list[Block] = []
    for block in blocks:
        if block.kind == "list-item":
            run.append(block)
            continue
        if run:
            grouped.append(Block(kind="list", items=_list_tree(run), ordered=run[0].ordered))
            run = []
        grouped.append(block)
    if run:
        grouped.append(Block(kind="list", items=_list_tree(run), ordered=run[0].ordered))
    return grouped


def _with_anchors(blocks: list[Block]) -> list[Block]:
    """Numbers the headings, once, so `id` and `href` cannot disagree."""
    anchor = 0
    numbered: list[Block] = []
    for block in blocks:
        if block.kind != "heading":
            numbered.append(block)
            continue
        anchor += 1
        numbered.append(replace(block, anchor=anchor))
    return numbered


def _heading_words(runs: list[Run]) -> Iterator[str]:
    """A heading's whitespace-separated words, lazily, run by run.

    `str.split()` per run rather than over the joined heading: a `Run.text` is
    already held to `_MAX_TEXT`, so one `split()` here is bounded work and
    `_take()` abandons the generator as soon as the row is full. Splitting the
    JOIN instead is what allocated a word object per word of a 3.8M-character
    heading before anything looked at how many of them fit in 80 characters.
    """
    for run in runs:
        yield from run.text.split()


def _outline(blocks: list[Block]) -> tuple[list[OutlineEntry], bool]:
    """The document outline, and whether it was clipped.

    Nothing here opens a part or reads an attribute: it is the headings this
    reader already parsed, in order. Emitted only from two headings up,
    because a one-heading "outline" is a list of one and a column of dead
    space beside the page.
    """
    headings = [block for block in blocks if block.kind == "heading"]
    if len(headings) < 2:
        return [], False
    entries: list[OutlineEntry] = []
    for block in headings[:_MAX_OUTLINE_ROWS]:
        # Collapsed to one line, because an outline row IS one line and a
        # heading carrying a soft break would otherwise put a `\n` in the
        # middle of it -- and collapsed THROUGH `_take()`, because the version
        # that wrote `" ".join("".join(run.text for run in block.runs).split())`
        # paid the whole heading to keep 80 characters of it. That was this
        # module's eighth round of one bug class and the third shape of it:
        # not a number the file declared and not a budget in the wrong unit,
        # but a bound applied AFTER its cost. Measured on a 22 KB `.docx`
        # whose one heading is 1,900 runs x 2,000 characters: 0.307 s and a
        # 54.0 MB allocation peak for an 81-character row, against 0.031 s
        # and 5.2 MB here for the byte-identical row.
        text = _take(_heading_words(block.runs), _MAX_OUTLINE_TEXT + 1, " ")
        if len(text) > _MAX_OUTLINE_TEXT:
            text = text[:_MAX_OUTLINE_TEXT] + "…"
        entries.append(OutlineEntry(text=text, level=block.level, anchor=block.anchor))
    return entries, len(headings) > _MAX_OUTLINE_ROWS


@dataclass(frozen=True)
class _Notes:
    """One document's caveats, in the five groups the fragment reveals
    separately: `notes` is true in every state, `flat`/`paged` are swapped by
    `office_preview.js` when it lays pages out, and `paper`/`squeezed` are
    swapped by a media query in `office.css` when the window overrules the
    file's page size. See `Preview` for why each split exists."""

    notes: list[str]
    flat: list[str]
    paged: list[str]
    paper: list[str]
    squeezed: list[str]


def _section_note(walk: _Walk) -> str | None:
    """What the reader is told about this file's SECTIONS, or nothing.

    BOTH sentences say "every page below uses the first one", so neither can be
    said when the first one is not what is below: `_page_setup()` refuses a
    paper it has no rule for, `walk.page` is then `None`, and the sheet on
    screen is `.office-doc`'s hard-coded Letter/1in -- neither the file's first
    section nor any other. For one round they shipped beside "the file's own
    page setup could not be shown", contradicting the sentence that is true in
    the same list.
    """
    if walk.page is None:
        return None
    if walk.varies:
        # An OBSERVED difference, never a count. `sections > 1` was the test
        # here for one round, and it states something the counter cannot see:
        # a continuous section break -- the ordinary way a `.docx` changes
        # column count mid-page -- copies the page setup verbatim, so every
        # such file was told its page setup changes when it does not.
        return "This file changes its page setup part-way through; every page below uses the first one."
    if walk.sections > 1:
        # What the counter alone does support, and it is worth saying: the
        # reader is looking at ONE paper for a document that declares several
        # sections, whether or not any of them disagreed.
        return "This file is divided into several sections; every page below uses the first one's page setup."
    return None


def _stopped_note(walk: _Walk, blocks: int) -> str | None:
    """Why the walk stopped, in the reader's words -- ONE SENTENCE PER REASON.

    Three different caps end `_document_blocks()` and only one of them is about
    paragraphs. A single flag printed the paragraph sentence for all of them,
    so a five-paragraph `.docx` whose `word/document.xml` passed
    `_MEMBER_BYTE_LIMIT` was told on screen that it "is longer than 400
    paragraphs" -- a false statement about the file, in the list whose entire
    purpose is the honest account of what was left out. The byte one is worded
    "reading stopped" for the same reason `Sheet.capped` is: that branch
    genuinely cannot tell how much is left.
    """
    if walk.stopped == "blocks":
        return f"This document is longer than {_MAX_BLOCKS} paragraphs; only the beginning is shown."
    if walk.stopped == "cells":
        return (
            f"This document's tables hold more cells than a preview draws ({_MAX_TABLE_CELLS:,}), "
            "so only the beginning is shown."
        )
    if walk.stopped == "tables":
        return f"This document holds more than {_MAX_BLOCKS} tables; only the beginning is shown."
    if walk.stopped == "bytes":
        return f"This document stores more data than a preview reads, so reading stopped after {blocks} blocks."
    if walk.stopped == "elements":
        return f"This document stores more markup than a preview reads, so reading stopped after {blocks} blocks."
    if walk.stopped == "depth":
        return f"This document nests its markup deeper than a preview reads, so reading stopped after {blocks} blocks."
    return None


def _table_cut_notes(walk: _Walk) -> list[str]:
    """The three per-table refusals, ONE SENTENCE PER REASON.

    The rule `_stopped_note()` states, applied to the three cuts that had no
    sentence at all: `_MAX_TABLE_ROWS` drops a table's rows, `_MAX_COLUMNS`
    drops a row's cells and `_MAX_TABLE_DEPTH` stops the descent into a table
    nested in a cell. Separate sentences because they are separate facts about
    possibly separate tables -- a document can lose rows off one and columns
    off another, and one merged sentence would not tell a reader which. See
    `_Budget` for what each of them measured before it spoke.
    """
    notes: list[str] = []
    if walk.rows_cut:
        notes.append(f"A table longer than {_MAX_TABLE_ROWS} rows shows its first {_MAX_TABLE_ROWS}.")
    if walk.columns_cut:
        notes.append(f"A table wider than {_MAX_COLUMNS} columns shows its first {_MAX_COLUMNS}.")
    if walk.depth_cut:
        notes.append(
            f"A table nested more than {_MAX_TABLE_DEPTH} deep inside another table's cell is not read that far."
        )
    return notes


def _document_notes(archive: zipfile.ZipFile, blocks: list[Block], walk: _Walk, outline_clipped: bool) -> _Notes:
    """The caveats this document's preview carries, in the five groups the
    fragment can reveal separately. Split out of `_read_document()` so the
    branch per caveat lives beside the caveat and not inside the reader."""
    # The page setup IS in the file, unlike where its pages break, and this
    # module now reads it -- bounded, then quantized to paper `office.css` has
    # a rule for, so what reaches the fragment is a class name and never a
    # number (see `_PAPERS`). Which sentence a reader gets is not decoration:
    # a fallback that is not reported makes the note a lie in exactly the case
    # where it matters, and the fallback is the common path by construction.
    #
    # THREE STATES, not two, and the third is why this is not one `notes` row.
    # "The page size is the file's own" is a claim about what is ON SCREEN,
    # and the paper is only at its own size while the window lets it be: under
    # `office.css`'s phone breakpoint `--page-squeeze` overrides the width AND
    # both margins, and this sentence shipped unconditionally through it
    # (measured: a 390px viewport, a 390px-wide sheet with 22.4px padding,
    # under "The page size is the file's own"). So where the geometry WAS
    # read, the claim ships as a pair that `office.css` swaps at the query
    # that does the squeezing -- one such query per paper band now, since A5
    # is narrower than the phone breakpoint and is squeezed by a rule of its
    # own, and none of them fires in the PAGED state, where the sheets keep
    # the file's paper however narrow the window gets. **Where it was NOT
    # read, the claim is a pair for the same reason** -- see the `else` branch
    # below, which said one unconditional sentence for a round while the page
    # it describes was being squeezed by the identical rule.
    paper_notes: list[str] = []
    squeezed_notes: list[str] = []
    notes = [
        # The other half of what a `<w:br w:type="page">` means. Its line break
        # is text the file contains and is kept (`_paragraph_runs`); its
        # BOUNDARY is not drawn, because honouring it would need `office.py`
        # to emit it as a block of its own and the pages either side of it
        # would then be two different kinds of boundary -- one the file
        # guarantees, one this preview computed -- drawn identically. That is
        # a fact still missing, so it is a note and not a silence.
        "A page break the author inserted ends its line, but is not drawn as a page boundary.",
        "Colours, fonts, sizes and alignment are not shown.",
        "Hyperlinks show their text; the link target is deliberately not rendered.",
    ]
    #: True only where no boundary is drawn -- which is what the fragment SHOWS
    #: until `office_preview.js` has laid the pages out, and forever if it
    #: never runs. Shipped visible for the same reason the sheet panes are.
    flat_notes = ["Pages are not shown here: this is one continuous sheet."]
    #: True only once boundaries exist. Shipped `hidden`; the script reveals
    #: these and removes the one above at the moment it actually paginates.
    paged_notes = [
        "These are this preview's pages, laid out in your browser: the file records its page setup, "
        "not where its text falls onto each page, so a boundary here may fall elsewhere in Word.",
    ]
    if (section_note := _section_note(walk)) is not None:
        notes.append(section_note)
    if any(block.kind == "list" for block in blocks):
        # The marker a list item gets here is this preview's, not the file's.
        # Word keeps start values, restarts and formats (`i`, `①`, `1.1`) in
        # `word/numbering.xml`, which this module does not open -- so every
        # list is a bullet and nothing on screen claims to be the file's own
        # number. That is the point: a `<ol>` renumbered from 1 shows `1.`
        # where Word shows `5.`, which is a false fact on screen, and this
        # feature's whole notes policy exists to refuse that shape.
        notes.append("List markers are this preview's own; the file's own numbering is not read.")
    if outline_clipped:
        notes.append(f"The outline lists the first {_MAX_OUTLINE_ROWS} headings only.")
    if walk.text_cut:
        # The document twin of `_text_budget_notes()`' last line, and it says
        # "cut short" rather than "shown whole" for the same reason.
        notes.append("This document holds more text than a preview shows, so some of it is cut short.")
    notes.extend(_table_cut_notes(walk))
    # Last of the notes about the document, and in the same place whichever of
    # the three states applies, so the geometry claim does not move around the
    # list depending on whether it could be read.
    if walk.page is not None:
        paper_notes.append("The page size is the file's own; its margins are shown to the nearest quarter inch.")
        squeezed_notes.append(
            "This window is too narrow for the file's own page size, so this page is shown at the window's width."
        )
    else:
        # **The fallback is a PAIR too**, and this was one `notes` row for a
        # round on the ground stated above -- "where it was not, the sheet is
        # this preview's own at every width and one unconditional sentence is
        # the whole truth". Measured, that is false: a fallback page carries
        # `office-page` and NOTHING else, so it matches `office.css`'s
        # `.office-page:not(.office-pg-a5)` and is squeezed at every width
        # <= 40rem exactly like a Letter page -- `--page-squeeze: 1.4rem`,
        # `width: auto`, 22.4px of padding at a 390px viewport -- while
        # `--page-w` is still 51rem and `--page-mh`/`--page-mv` still 6rem.
        # So the ONE state where this preview cannot show the file's geometry
        # was also the one state where it misstated its own, with no second
        # sentence for the media query to swap in.
        paper_notes.append(
            "The page size and margins are this preview's own; the file's own page setup could not be shown."
        )
        squeezed_notes.append(
            "The file's own page setup could not be shown, and this window is too narrow for this preview's "
            "own page size, so this page is shown at the window's width."
        )
    if (stopped_note := _stopped_note(walk, len(blocks))) is not None:
        notes.insert(0, stopped_note)
    if (media := _media_note(archive, "word/media/")) is not None:
        notes.insert(0, media)
    return _Notes(notes, flat_notes, paged_notes, paper_notes, squeezed_notes)


def _read_document(archive: zipfile.ZipFile) -> Preview:
    if "word/document.xml" not in archive.namelist():
        raise OfficePreviewError("This does not look like a Word document.")
    try:
        handle = archive.open("word/document.xml")
    except (KeyError, *_MEMBER_READ_ERRORS) as exc:
        raise OfficePreviewError("This file could not be read -- it may be corrupt.") from exc
    walk = _document_blocks(handle)
    blocks, page = walk.blocks, walk.page
    del blocks[_MAX_BLOCKS:]
    if not blocks:
        # WHICH of the two, the same distinction `_read_spreadsheet()` draws
        # over an empty sheet list: "no readable text could be found in this
        # document" is a claim about the FILE, and it is false when the walk
        # stopped at one of its own caps before reaching any. A `.docx` of
        # 28,000 `<w:sectPr>`-bearing paragraphs and one sentence at the end
        # is exactly that shape.
        raise _no_content_error(
            archive,
            "word/media/",
            _stopped_note(walk, 0) or "No readable text could be found in this document.",
        )
    blocks = _with_anchors(_group_lists(blocks))
    outline, outline_clipped = _outline(blocks)
    caveats = _document_notes(archive, blocks, walk, outline_clipped)
    return Preview(
        kind="document",
        blocks=blocks,
        outline=outline,
        notes=caveats.notes,
        page_class=page.css_class if page is not None else "",
        flat_notes=caveats.flat,
        paged_notes=caveats.paged,
        paper_notes=caveats.paper,
        squeezed_notes=caveats.squeezed,
    )


# -- entry point ---------------------------------------------------------------


def preview(path: Path) -> Preview:
    """Reads one attachment into a `Preview`, or raises `OfficePreviewError`.

    Nothing derived from `path` reaches the result -- not the filename, not
    the directory. The dialog gets its heading from the anchor the reader
    clicked, which the page already rendered and escaped, so this module never
    has to decide how much of a filesystem path is safe to put in front of a
    reader. That is also why every `OfficePreviewError` message here is built
    from fixed sentences and, at most, a count of the file's own members --
    never from anything derived from the path.

    **The backstop.** Everything below the suffix check is wrapped, because
    "every failure is an `OfficePreviewError`" was a claim about this module
    having enumerated every raising expression correctly, and it had not: a
    heading style ending in a superscript two, a `<v>1e999</v>`, a merge
    reference with 5,000 digits in it and a corrupt deflate stream were each
    an unhandled exception out of an unauthenticated GET -- a 500 where the
    contract promises a panel and a working download button. Each of those is
    fixed at its source and tested there; this converts the NEXT one, which is
    a bug either way, into the same degraded panel rather than into an outage
    in the one process that serves the whole wiki. It is logged with a
    traceback because an operator has to be able to find it, and it is last
    rather than instead of the specific handlers, which say something truer to
    the reader than "corrupt" does.

    **This used to read "everything BELOW `zipfile.ZipFile`", and the one
    statement it left outside was the one that 500ed.** `_RealGetContents`
    raises `NotImplementedError` -- a `RuntimeError`, which this module's own
    `_MEMBER_READ_ERRORS` comment already knew `zipfile` raises -- for any
    central-directory record whose `version needed to extract` byte exceeds
    `zipfile.MAX_EXTRACT_VERSION`, and the constructor's hand-written tuple
    listed neither. One byte at CD offset +6 was an uncaught exception out of
    an unauthenticated GET (Word writes 20 there, so no real file trips it).
    The open is inside the wrapped region now, so the property is structural
    rather than a claim about that tuple being complete; the tuple is
    `_MEMBER_READ_ERRORS` for the same reason.
    """
    suffix = path.suffix.lower()
    if suffix not in (".xlsx", ".docx"):
        raise OfficePreviewError("This kind of file cannot be previewed.")
    try:
        try:
            archive = zipfile.ZipFile(path)
        except _MEMBER_READ_ERRORS as exc:
            # A `.docx` that is really a text file lands here, which is the
            # common case for a renamed export -- and the reason the message
            # names the shape of the problem rather than the exception.
            raise OfficePreviewError(
                "This file is not a readable Office file -- it may be corrupt or renamed."
            ) from exc
        with archive:
            if suffix == ".xlsx":
                return _read_spreadsheet(archive)
            return _read_document(archive)
    except OfficePreviewError:
        raise
    except Exception as exc:
        logger.exception("office preview raised an unexpected %s -- degraded to a preview error", type(exc).__name__)
        raise OfficePreviewError("This file could not be previewed -- it may be corrupt.") from exc
