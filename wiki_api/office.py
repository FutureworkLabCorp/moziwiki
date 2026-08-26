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

1. **Nothing is ever `read()` whole, and nothing is ever *expanded* whole
   either.** `_read_capped()` decompresses at most `_MEMBER_BYTE_LIMIT` bytes
   per part, and the sheet/document walkers stop *feeding* the parser once
   their row/block caps are met -- so a 30,000-row export costs the first 200
   rows, not all of it. Measured on a zip bomb (2,094,003 bytes on disk
   declaring 2,147,503,226 uncompressed): `openpyxl` returns after 23.6 s and
   2.36 GB of RSS; this module answers in milliseconds because it stops
   reading. Bytes are only half of it: a cap on what is READ does not bound
   work driven by what a part *declares*, which is how a 1,029-byte workbook
   holding one `<mergeCell ref="A1:XFD1048576"/>` used to drive this process
   past 2.4 GB of RSS and run for minutes (measured on this branch, before
   `_merge_map()` was bounded by the display window instead of by the
   declared range).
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
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

#: The OOXML namespaces this module reads. Written out rather than derived
#: from the document, because a part that declares a *different* namespace for
#: `w:p` is not a Word document this code understands and should fail the
#: "no blocks found" check below rather than be half-read.
_SPREADSHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_DOCUMENT_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_PACKAGE_REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_OFFICE_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"

#: Hard ceiling on how many DECOMPRESSED bytes one zip member may contribute.
#: The number that bounds what this route READS: a zip bomb's ratio is
#: irrelevant if the reader stops at 4 MiB, and unlike a declared-size
#: pre-check (which a forged local header can lie about, though `zipfile`
#: catches that with a CRC error) it is a property of what we did, not of what
#: the file said about itself. Sheets and documents usually stop far earlier
#: -- the walkers quit feeding the parser once their caps are met.
#:
#: It is NOT on its own the number that bounds the route, which this comment
#: used to claim: bytes read and work done are different quantities, and a
#: `<mergeCell>` costs 38 bytes to store and can name 17 billion cells. The
#: display budgets below are what bound the second, and `_merge_map()` spends
#: them rather than the file's own arithmetic.
_MEMBER_BYTE_LIMIT = 4 * 1024 * 1024

#: How much of a part is decompressed per turn of the streaming walkers. Also
#: the unit the DTD scan has to survive: see `_XmlPart`.
_CHUNK_BYTES = 64 * 1024

#: What `zipfile` raises while decompressing a member, in one place because
#: three call sites need the same list and one of them was missing `zlib.error`
#: -- a corrupt deflate stream (an interrupted Dropbox sync is enough) escaped
#: the streaming readers as an unhandled exception and 500ed the route.
#: `RuntimeError` covers an encrypted member and, through `NotImplementedError`,
#: an unsupported compression method; `ValueError` a closed/unseekable handle.
_MEMBER_READ_ERRORS = (zipfile.BadZipFile, OSError, RuntimeError, EOFError, ValueError, zlib.error)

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
#: `_MAX_COLUMNS` is 40 because the vault's widest real sheet is 38 columns
#: (`2026-집행원장.xlsx`, `월별 집행 상세`) and was losing 8 of them; with 40
#: and the shared budget, that workbook renders complete -- 5,388 cells, 159
#: KB, ~60 ms, against 3,890 cells and 117 KB before.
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
#: One cell/run holding megabytes of text is a legitimate shape (a pasted
#: log), and pushing it into the modal helps nobody. Truncation is marked with
#: an ellipsis so it cannot be mistaken for the whole value.
_MAX_TEXT = 2000

#: Excel's day-zero. 1899-12-30 rather than 1900-01-01 because serial 60 is
#: the day that does not exist (Excel keeps Lotus 1-2-3's 1900-leap-year bug),
#: and offsetting the epoch by two days is how every implementation absorbs it
#: for dates after that -- which is every date anyone stores.
#: Naive on purpose: a spreadsheet serial carries no timezone, and attaching
#: one here would invent a fact the file does not contain.
_EXCEL_EPOCH = datetime(1899, 12, 30)

#: Built-in `numFmtId`s that mean "this number is a date and/or a time"
#: (ECMA-376 §18.8.30's implied formats). 27-36 and 50-58 are the CJK
#: calendar formats -- worth having by name in a wiki whose content is
#: substantially Korean.
_DATE_FORMAT_IDS = frozenset({14, 15, 16, 17, 22, *range(27, 37), *range(50, 59)})
_TIME_FORMAT_IDS = frozenset({18, 19, 20, 21, 45, 46, 47})
_PERCENT_FORMAT_IDS = frozenset({9, 10})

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

#: `Heading3` -> level 3, anchored, ASCII-only and length-bounded. The gate
#: this replaces was `lowered.startswith("heading") and lowered[7:].isdigit()`
#: in front of an `int()`, and `str.isdigit()` is true for code points `int()`
#: refuses: a `.docx` whose style was `Heading` + U+00B2 (a superscript two)
#: raised `ValueError` out of the route as a 500. A style of 4,300+ ASCII
#: digits did the same, from the same `int()`. A style name that is not one of
#: `Heading1`..`Heading999` is simply not a heading, which is the branch that
#: was always there.
_HEADING_STYLE_RE = re.compile(r"heading([0-9]{1,3})")

#: The two tokens that open a DTD, and how much of the previous chunk a scan
#: has to carry to see one that straddles a boundary.
_DTD_TOKENS = (b"<!doctype", b"<!entity")
_DTD_CARRY = max(len(token) for token in _DTD_TOKENS) - 1

#: The byte signatures expat auto-detects as an encoding that is NOT
#: ASCII-compatible (XML 1.0 Appendix F): the UTF-16/UTF-32 BOMs, the BOM-less
#: shapes it recognises from the first four bytes of `<?xm`, and EBCDIC. Every
#: one of them makes an ASCII byte scan blind, which is exactly how a UTF-16
#: `<!DOCTYPE` used to reach expat.
_NON_UTF8_SIGNATURES = (
    b"\x00\x00\xfe\xff",
    b"\xff\xfe\x00\x00",
    b"\xfe\xff",
    b"\xff\xfe",
    b"\x00\x00\x00<",
    b"<\x00\x00\x00",
    b"\x00<\x00?",
    b"<\x00?\x00",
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
    #: `capped`: the 4 MiB member limit stopped the read. Reported separately
    #: and worded as "reading stopped" rather than "the sheet is longer",
    #: because that one genuinely cannot tell whether anything was left.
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
class Block:
    """One top-level piece of a Word document.

    `kind` is one of `heading`, `paragraph`, `list-item`, `table`. A single
    flat list rather than a tree: the only nesting a preview needs is a
    table's rows, and a flat list is what a Jinja `{% for %}` can render
    without recursion.
    """

    kind: str
    runs: list[Run] = field(default_factory=list)
    rows: list[list[Cell]] = field(default_factory=list)
    level: int = 0
    ordered: bool = False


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
    notes: list[str] = field(default_factory=list)


# -- zip + XML plumbing --------------------------------------------------------


def _read_capped(archive: zipfile.ZipFile, name: str) -> tuple[bytes, bool]:
    """Decompresses at most `_MEMBER_BYTE_LIMIT` bytes of one part.

    `ZipFile.open()` + a bounded `read()` rather than `ZipFile.read()`:
    `read()` materializes whatever the member decompresses to, which for a
    bomb is gigabytes. A bounded read decompresses lazily and stops, so the
    ratio between the stored and the real size stops being interesting.

    Returns `(data, truncated)`. A truncated part is still worth parsing --
    `_XmlPart` is a pull parser, which yields every element that
    closed before the cut and simply never sees the rest -- so the caller gets
    the first N rows of a huge sheet instead of an error.
    """
    try:
        with archive.open(name) as handle:
            data = handle.read(_MEMBER_BYTE_LIMIT + 1)
    except KeyError as exc:
        raise OfficePreviewError("This file is missing a part that every file of its type has.") from exc
    except _MEMBER_READ_ERRORS as exc:
        # `BadZipFile` covers a forged size or a bad CRC (measured: forging a
        # member's uncompressed size DOWN buys "Bad CRC-32", not a larger
        # read); see `_MEMBER_READ_ERRORS` for the rest.
        raise OfficePreviewError("This file could not be read -- it may be corrupt or password-protected.") from exc
    if len(data) > _MEMBER_BYTE_LIMIT:
        return data[:_MEMBER_BYTE_LIMIT], True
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
    """

    def __init__(self) -> None:
        self._parser = ET.XMLPullParser(("end",))
        self._carry = b""
        self._started = False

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

    def drain(self) -> list[ET.Element]:
        """Every element that has closed since the last call."""
        try:
            return [element for _event, element in self._parser.read_events()]
        except ET.ParseError as exc:
            raise OfficePreviewError("This file's contents could not be read -- it may be corrupt.") from exc


def _elements(data: bytes) -> list[ET.Element]:
    """Every element that closed in one whole (possibly truncated) part."""
    part = _XmlPart()
    part.feed(data)
    return part.drain()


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


#: The cell a padded column stands in for. Shared because `Cell` is frozen
#: and every one of these is identical.
_BLANK = Cell(text="")


def _clip(text: str) -> str:
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + "…"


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


def _format_kinds(data: bytes) -> tuple[dict[int, str], set[int]]:
    """Reads `xl/styles.xml` into `(style index -> "date"/"time"/"percent", bold style indexes)`.

    Only the three format families a reader would otherwise be *misled* by are
    resolved. A currency or accounting format is left as its stored number and
    named in `notes`: showing `1234567.891` where Excel shows `₩1,234,568` is
    a visible approximation, while showing `46260` where Excel shows a date is
    not an approximation at all -- it is a different fact.
    """
    bold_fonts: set[int] = set()
    number_formats: dict[int, str] = {}
    bold_styles: set[int] = set()
    custom: dict[int, str] = {}
    font_index = 0
    for element in _elements(data):
        name = _local(element, _SPREADSHEET_NS)
        if name == "numFmt":
            try:
                custom[int(element.get("numFmtId", "-1"))] = element.get("formatCode", "")
            except ValueError:
                continue
        elif name == "font":
            # Counted by document order, which IS the index a `cellXfs` entry's
            # `fontId` refers to. `numFmt` elements are read the same way but
            # keyed by their own declared id, because those are not positional.
            if element.find(f"{_SPREADSHEET_NS}b") is not None:
                bold_fonts.add(font_index)
            font_index += 1
        elif name == "cellXfs":
            _read_cell_xfs(element, custom, bold_fonts, number_formats, bold_styles)
    return number_formats, bold_styles


def _read_cell_xfs(element, custom, bold_fonts, number_formats, bold_styles) -> None:
    """Fills the two style lookups from the `cellXfs` element's own children.

    Read from the element rather than by counting `xf` end-events, and that is
    the whole reason this is a function: `cellStyleXfs` holds `xf` elements
    too, and only `cellXfs`' own children are what a cell's `s` attribute
    indexes. Counting events would offset every style by the length of the
    other list -- silently, since both lists are full of plausible values.
    """
    for index, xf in enumerate(element):
        try:
            format_id = int(xf.get("numFmtId", "0"))
        except ValueError:
            format_id = 0
        kind = _format_kind(format_id, custom.get(format_id))
        if kind is not None:
            number_formats[index] = kind
        try:
            if int(xf.get("fontId", "0")) in bold_fonts:
                bold_styles.add(index)
        except ValueError:
            continue


def _format_kind(format_id: int, code: str | None) -> str | None:
    if code:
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
    if format_id in _TIME_FORMAT_IDS:
        return "time"
    return None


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
    if kind in ("date", "time"):
        try:
            moment = _EXCEL_EPOCH + timedelta(days=value)
        except (OverflowError, OSError, ValueError):
            return raw
        if kind == "time":
            return moment.strftime("%H:%M:%S")
        if moment.hour or moment.minute or moment.second:
            return moment.strftime("%Y-%m-%d %H:%M:%S")
        return moment.strftime("%Y-%m-%d")
    if kind == "percent":
        return _plain_number(value * 100) + "%"
    return _plain_number(value)


def _plain_number(value: float) -> str:
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    # `repr`-style rather than a fixed number of decimals: the stored value
    # is what the cell holds, and rounding it here would invent a precision
    # decision the file never made.
    return f"{value:g}" if abs(value) >= 1e-4 else repr(value)


def _shared_strings(archive: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in archive.namelist():
        # openpyxl-written workbooks use inline strings and have no shared
        # table at all; Excel-written ones always do. Both shapes are read.
        return []
    data, _truncated = _read_capped(archive, "xl/sharedStrings.xml")
    strings: list[str] = []
    for element in _elements(data):
        if _local(element, _SPREADSHEET_NS) == "si":
            strings.append(_clip(_si_text(element)))
    return strings


def _si_text(element: ET.Element) -> str:
    """All `<t>` descendants joined -- a shared string split across `<r>` runs
    (any string Excel wrote with mixed formatting) is one value, not several."""
    return "".join(node.text or "" for node in element.iter(f"{_SPREADSHEET_NS}t"))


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


def _sheet_targets(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
    """`[(sheet name, part name)]` in workbook order.

    Resolved through `xl/_rels/workbook.xml.rels` rather than assuming
    `xl/worksheets/sheetN.xml`: the numbering does not have to match the tab
    order, and a workbook whose first tab is `sheet3.xml` is ordinary.
    """
    data, _truncated = _read_capped(archive, "xl/workbook.xml")
    # `_clip()`, like every other string this module takes out of a file.
    # `xl/workbook.xml` is bounded only by `_MEMBER_BYTE_LIMIT`, and a sheet
    # name is now emitted THREE times per sheet (the tab, the pane's heading
    # and the `<caption>`): four 900,001-character names in a 5,565-byte
    # workbook rendered a 7,202,662-byte fragment, none of it visible --
    # `.office-tab > span` clips at 14rem and `.sr-only` hides the caption
    # outright. Excel's own maximum is 31 characters; `_MAX_TEXT` is the
    # limit every other string here already gets, and one limit is easier to
    # keep true than two.
    sheets = [
        (_clip(element.get("name") or "Sheet"), element.get(f"{_OFFICE_REL_NS}id") or "")
        for element in _elements(data)
        if _local(element, _SPREADSHEET_NS) == "sheet"
    ]
    rels_data, _rels_truncated = _read_capped(archive, "xl/_rels/workbook.xml.rels")
    targets = {
        element.get("Id") or "": element.get("Target") or ""
        for element in _elements(rels_data)
        if _local(element, _PACKAGE_REL_NS) == "Relationship"
    }
    names = set(archive.namelist())
    resolved: list[tuple[str, str]] = []
    for name, relationship_id in sheets:
        target = targets.get(relationship_id, "")
        if not target:
            continue
        part = target[1:] if target.startswith("/") else f"xl/{target}"
        if part in names:
            resolved.append((name, part))
    return resolved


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


def _collect_merge(tail: list[ET.Element], rows, element: ET.Element) -> bool:
    """Keeps one `<mergeCell>` if `_merge_map()` could still honour it.

    HOW MANY merge elements there are is a quantity the file declares, and it
    was the last one in this module taken on trust. `_merge_map()` bounds the
    work each merge costs, but a merge it will never honour still had to be
    parsed and held: 140,000 `<mergeCell ref="A1:A2"/>` on a two-row sheet is
    a 9,205-byte attachment that cost 341 ms and 53.9 MB of traced heap
    (measured), and 8 ms and 1.5 MB with this bound.

    The bound is `_merge_map()`'s own window budget -- it can honour at most
    one merge per cell of the window it spends -- so nothing that could have
    been shown is dropped. `mergeCells` follows `sheetData` in schema order,
    so `rows` is final by the time any of this runs.

    `False` means "and there is no point reading further", which is what stops
    the caller feeding the parser.
    """
    if len(tail) >= max(1, len(rows)) * _MAX_COLUMNS:
        return False
    tail.append(element)
    return True


def _read_sheet(archive: zipfile.ZipFile, name: str, part: str, strings: list[str], styles, budget: int) -> Sheet:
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
    number_formats, bold_styles = styles
    try:
        handle = archive.open(part)
    except (KeyError, zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise OfficePreviewError("This file could not be read -- it may be corrupt.") from exc
    # Kept as `(sheet row number, cells)`, not a bare list: a worksheet's rows
    # are SPARSE (`<row r="1">` then `<row r="3">` -- Excel writes no element
    # for an empty row), so list position and row number diverge the moment a
    # sheet has a blank line in it. An earlier version keyed merges by
    # position and put `A9:C9`'s span on the eleventh row's first cell, three
    # rows below the one the file actually merged.
    rows: list[tuple[int, list[Cell]]] = []
    tail: list[ET.Element] = []
    merges_full = False
    truncated = False
    capped = False
    wide = False
    consumed = 0
    widest = 0
    row_number = -1
    with handle:
        part = _XmlPart()
        while True:
            chunk = _next_chunk(handle)
            if not chunk:
                break
            consumed += len(chunk)
            part.feed(chunk)
            for element in part.drain():
                tag = _local(element, _SPREADSHEET_NS)
                if tag == "row":
                    row_number = _row_number(element, row_number)
                    if not truncated and len(rows) < _MAX_ROWS and len(rows) * widest < budget:
                        cells, clipped = _read_row(element, strings, number_formats, bold_styles)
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
                    element.clear()
                elif tag == "mergeCell":
                    merges_full = not _collect_merge(tail, rows, element)
            if truncated or merges_full:
                # Stop DECOMPRESSING, not just stop collecting: this is what
                # makes a huge sheet cost the same as a small one, and it is
                # why merges are missing from a sheet cut off at the row cap
                # (they follow `sheetData`). The same rule now ends the merge
                # list itself, so the tree the parser holds is bounded by one
                # chunk rather than by the file.
                break
            if consumed > _MEMBER_BYTE_LIMIT:
                capped = True
                break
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
    )


def _read_row(element: ET.Element, strings: list[str], number_formats: dict[int, str], bold_styles: set[int]):
    """`(cells, refused_one)` for one `<row>`.

    The second half is REPORTED rather than left to be inferred from
    `len(cells)`, and the difference is a note that lies: a row of exactly
    `_MAX_COLUMNS` columns is full, not truncated, and `len(row) >=
    _MAX_COLUMNS` cannot tell those apart -- a sheet with exactly 30 columns,
    all 30 of them rendered, was told "Only the first 30 columns of a wide
    sheet are shown." `notes` is this feature's honesty mechanism, so a false
    entry in it costs more than the same off-by-one would anywhere else.
    """
    cells: list[Cell] = []
    column = -1
    for node in element:
        if _local(node, _SPREADSHEET_NS) != "c":
            continue
        column = _column_index(node.get("r"), column)
        while len(cells) < column and len(cells) < _MAX_COLUMNS:
            cells.append(Cell(text=""))
        if len(cells) >= _MAX_COLUMNS:
            return cells, True
        cells.append(_read_cell(node, strings, number_formats, bold_styles))
    return cells, False


def _read_cell(node: ET.Element, strings: list[str], number_formats: dict[int, str], bold_styles: set[int]) -> Cell:
    try:
        style = int(node.get("s", "-1"))
    except ValueError:
        style = -1
    bold = style in bold_styles
    cell_type = node.get("t", "n")
    value = node.find(f"{_SPREADSHEET_NS}v")
    raw = (value.text or "") if value is not None else ""
    if cell_type == "s":
        try:
            index = int(raw)
        except ValueError:
            return Cell(text="", bold=bold)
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
        return Cell(text="TRUE" if raw == "1" else "FALSE", bold=bold)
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
    return Cell(text=_format_number(raw, number_formats.get(style)), bold=bold, numeric=True)


def _apply_merges(rows, spans, budget) -> tuple[list[Row], int, bool]:
    """Turns `<mergeCell>` ranges into `colspan`/`rowspan`, in RENDER order.

    Returns `(rows, sheet width, overflowed)`. The width is what the A/B/C
    header row is built from, and it is the widest row's OCCUPIED column count
    -- not `max(len(row))`, which undercounts every merged row.

    **This runs the same anchoring algorithm the browser will**, which is the
    property the grid's straight right edge rests on and the one this used to
    approximate. A cell is suppressed because a `rowspan` THIS FUNCTION
    ALREADY EMITTED reaches down into its slot (`carry`, the exact shape
    `office_preview.js`'s `buildIndex` and the suite's `_Slots` parser both
    use), never because the file's declared merge ranges say the coordinate is
    covered. The two disagree on any file that contradicts itself, and each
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
    copied from the file. The two differ whenever a merge covers a row Excel
    wrote no element for (an empty row inside the range) or a row past the
    display cap: a `rowspan="2"` on the last rendered row would reach into a
    row that is not in the table, which browsers absorb by stretching the
    table -- a layout that no longer resembles the sheet it is previewing.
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
                    carry[column + offset] = rowspan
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


def _read_spreadsheet(archive: zipfile.ZipFile) -> Preview:
    targets = _sheet_targets(archive)
    if not targets:
        raise _no_content_error(archive, "xl/media/", "No sheets could be found in this file.")
    strings = _shared_strings(archive)
    styles = ({}, set())
    if "xl/styles.xml" in archive.namelist():
        style_data, _truncated = _read_capped(archive, "xl/styles.xml")
        styles = _format_kinds(style_data)
    shown = targets[:_MAX_SHEETS]
    sheets: list[Sheet] = []
    remaining = _MAX_CELLS
    for position, (name, part) in enumerate(shown):
        # Every later sheet is holding `_MIN_SHEET_CELLS` back, so an enormous
        # first sheet cannot leave tab 4 empty.
        reserved = _MIN_SHEET_CELLS * (len(shown) - position - 1)
        sheet = _read_sheet(archive, name, part, strings, styles, max(_MIN_SHEET_CELLS, remaining - reserved))
        sheets.append(sheet)
        # Charged for what the fragment actually emits, padding included --
        # that is the quantity the reader's browser and this process both pay,
        # and now also the quantity `_read_sheet()` spent to produce it.
        remaining -= grid_cells(sheet)
    notes = [
        # Named one attribute at a time rather than by the family, because
        # "fonts are not shown" was the almost-true kind: `_read_cell()` reads
        # `<b/>` off the cell's style and the macro emits `class="office-b"`,
        # so the file's BOLD is shown and has been all along (the vault's own
        # `2026-집행원장.xlsx` has 90 bold cells). A reader who checks one
        # sentence of `notes` against the file and finds it wrong has no
        # reason to believe the other four.
        "Cell colours, borders, italics and the file's own column widths are not shown; bold is.",
        # The grid's own trade, said out loud: `table-layout: fixed` is what
        # makes the frozen header and row numbers hold their place while a
        # sheet scrolls, and it is also what clips a long value.
        #
        # It used to go on: "select a cell to read its value above the grid".
        # That half is an instruction about a control that does not exist
        # unless `office_preview.js` built it -- the readout bar is
        # deliberately not in this fragment, and `initGrid()` is deliberately
        # wrapped in a `try/catch` that degrades to the plain stack. Clipping
        # is CSS and happens either way, so the true half stays here and the
        # instruction moved into the bar's own placeholder ("Select a cell to
        # see its value."), where it cannot appear unless it works.
        "Every column is the same width here, so a value wider than its column is cut off on screen.",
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
        "Currency and accounting formats show the stored number; dates, times and percentages "
        "are converted, at full precision rather than the file's chosen digit places.",
        "A formula cell shows the value saved with the file, and is blank if the file saved none.",
    ]
    if len(targets) > _MAX_SHEETS:
        notes.insert(0, f"Showing the first {_MAX_SHEETS} of {len(targets)} sheets.")
    # PER SHEET, and naming the sheet. With tabs, three of the four sheets are
    # off screen, so "a sheet was longer than 200 rows" no longer tells a
    # reader which grid in front of them is the incomplete one -- and with a
    # shared budget it is not even a fixed number any more. Built in reverse
    # so the first sheet's fact ends up first.
    for sheet in reversed(sheets):
        if sheet.capped:
            notes.insert(
                0,
                f"“{sheet.name}”: this sheet stores more data than a preview reads, so reading stopped "
                f"after {len(sheet.rows)} rows.",
            )
        elif sheet.truncated:
            notes.insert(0, f"“{sheet.name}”: only the first {len(sheet.rows)} rows are shown.")
        if sheet.wide:
            notes.insert(0, f"“{sheet.name}”: only the first {_MAX_COLUMNS} columns are shown.")
    if (media := _media_note(archive, "xl/media/")) is not None:
        notes.insert(0, media)
    return Preview(kind="spreadsheet", sheets=sheets, notes=notes)


# -- documents -----------------------------------------------------------------


def _paragraph_runs(paragraph: ET.Element) -> list[Run]:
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
    """
    runs: list[Run] = []
    for node in paragraph.iter():
        name = _local(node, _DOCUMENT_NS)
        if name != "r":
            continue
        properties = node.find(f"{_DOCUMENT_NS}rPr")
        bold = properties is not None and properties.find(f"{_DOCUMENT_NS}b") is not None
        italic = properties is not None and properties.find(f"{_DOCUMENT_NS}i") is not None
        text = ""
        for child in node:
            child_name = _local(child, _DOCUMENT_NS)
            if child_name == "t":
                text += child.text or ""
            elif child_name in ("br", "cr"):
                text += "\n"
            elif child_name == "tab":
                text += "\t"
        if text:
            runs.append(Run(text=_clip(text), bold=bold, italic=italic))
    return runs


def _paragraph_block(paragraph: ET.Element) -> Block | None:
    runs = _paragraph_runs(paragraph)
    properties = paragraph.find(f"{_DOCUMENT_NS}pPr")
    style = ""
    numbered = False
    if properties is not None:
        style_element = properties.find(f"{_DOCUMENT_NS}pStyle")
        style = (style_element.get(f"{_DOCUMENT_NS}val") or "") if style_element is not None else ""
        numbered = properties.find(f"{_DOCUMENT_NS}numPr") is not None
    lowered = style.lower()
    heading = _HEADING_STYLE_RE.fullmatch(lowered)
    if heading is not None:
        if not runs:
            return None
        # Clamped to 1..6, which is the range `_macros.html` says it can rely
        # on when it maps a level to `h(level + 2)`: `Heading0` is a style name
        # a file may carry, and level 0 put an `h2` -- the dialog's own title
        # level -- inside the dialog.
        return Block(kind="heading", runs=runs, level=max(1, min(int(heading.group(1)), 6)))
    if numbered or lowered.startswith("list"):
        if not runs:
            return None
        return Block(kind="list-item", runs=runs, ordered="number" in lowered)
    if not runs:
        # An empty paragraph is Word's blank line. Dropped rather than
        # rendered: a document written with a blank line between every
        # paragraph would otherwise double its own height in the modal.
        return None
    return Block(kind="paragraph", runs=runs)


def _table_block(table: ET.Element) -> Block | None:
    rows: list[list[Cell]] = []
    for row in table:
        if _local(row, _DOCUMENT_NS) != "tr":
            continue
        if len(rows) >= _MAX_TABLE_ROWS:
            break
        cells: list[Cell] = []
        for cell in row:
            if _local(cell, _DOCUMENT_NS) != "tc":
                continue
            properties = cell.find(f"{_DOCUMENT_NS}tcPr")
            colspan = 1
            if properties is not None:
                span = properties.find(f"{_DOCUMENT_NS}gridSpan")
                if span is not None:
                    try:
                        # Clamped to `_MAX_COLUMNS`, which is the same refusal
                        # `_row_number()` and `_CELL_REF_RE` make: a count the
                        # FILE declares, emitted straight into an attribute.
                        # `int()` alone let `<w:gridSpan w:val="9"*300/>` put a
                        # 300-digit `colspan` in the fragment (measured) -- an
                        # `int`, so not an injection, but not a column count
                        # either, and HTML clamps it to 1000 anyway.
                        colspan = min(max(1, int(span.get(f"{_DOCUMENT_NS}val") or "1")), _MAX_COLUMNS)
                    except ValueError:
                        colspan = 1
            text = "\n".join(
                "".join(run.text for run in _paragraph_runs(child))
                for child in cell
                if _local(child, _DOCUMENT_NS) == "p"
            ).strip()
            cells.append(Cell(text=_clip(text), colspan=colspan))
        if cells:
            rows.append(cells)
    return Block(kind="table", rows=rows) if rows else None


def _document_blocks(handle) -> tuple[list[Block], bool]:
    """Walks `word/document.xml` into blocks, stopping at the first cap it hits.

    Returns `(blocks, stopped_early)`. Two things are load-bearing here:

    - **It stops FEEDING the parser**, not just collecting. A 400,000-paragraph
      `.docx` compresses to 79,933 bytes; parsing it whole and applying the cap
      afterwards costs ~1 GB in the one process that serves the wiki (measured
      -- `mammoth` on that same file: 7,964 ms and 979 MB of heap).
    - **`pending` is local.** End-events arrive innermost-first, so every
      paragraph INSIDE a table is reported before the `w:tbl` that owns it;
      they are held and reconciled when the table closes. Remembering that in
      module state instead would be shared across concurrent readers, since
      this route runs on FastAPI's threadpool.
    """
    blocks: list[Block] = []
    pending: list[tuple[ET.Element, Block]] = []
    consumed = 0
    with handle:
        part = _XmlPart()
        while True:
            chunk = _next_chunk(handle)
            if not chunk:
                break
            consumed += len(chunk)
            part.feed(chunk)
            for element in part.drain():
                name = _local(element, _DOCUMENT_NS)
                if name == "p":
                    block = _paragraph_block(element)
                    if block is not None:
                        pending.append((element, block))
                elif name == "tbl":
                    inside = {id(paragraph) for paragraph in element.iter(f"{_DOCUMENT_NS}p")}
                    blocks.extend(block for paragraph, block in pending if id(paragraph) not in inside)
                    pending = []
                    table = _table_block(element)
                    if table is not None:
                        blocks.append(table)
            if len(blocks) + len(pending) >= _MAX_BLOCKS or consumed > _MEMBER_BYTE_LIMIT:
                blocks.extend(block for _paragraph, block in pending)
                return blocks, True
    blocks.extend(block for _paragraph, block in pending)
    return blocks, False


def _read_document(archive: zipfile.ZipFile) -> Preview:
    if "word/document.xml" not in archive.namelist():
        raise OfficePreviewError("This does not look like a Word document.")
    try:
        handle = archive.open("word/document.xml")
    except (KeyError, zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise OfficePreviewError("This file could not be read -- it may be corrupt.") from exc
    blocks, over_budget = _document_blocks(handle)
    del blocks[_MAX_BLOCKS:]
    if not blocks:
        raise _no_content_error(archive, "word/media/", "No readable text could be found in this document.")
    notes = [
        "Colours, fonts, sizes and alignment are not shown.",
        "Hyperlinks show their text; the link target is deliberately not rendered.",
    ]
    if over_budget:
        notes.insert(0, f"This document is longer than {_MAX_BLOCKS} paragraphs; only the beginning is shown.")
    if (media := _media_note(archive, "word/media/")) is not None:
        notes.insert(0, media)
    return Preview(kind="document", blocks=blocks, notes=notes)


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

    **The backstop.** Everything below `zipfile.ZipFile` is wrapped, because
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
    """
    suffix = path.suffix.lower()
    if suffix not in (".xlsx", ".docx"):
        raise OfficePreviewError("This kind of file cannot be previewed.")
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        # A `.docx` that is really a text file lands here, which is the
        # common case for a renamed export -- and the reason the message
        # names the shape of the problem rather than the exception.
        raise OfficePreviewError("This file is not a readable Office file -- it may be corrupt or renamed.") from exc
    try:
        with archive:
            if suffix == ".xlsx":
                return _read_spreadsheet(archive)
            return _read_document(archive)
    except OfficePreviewError:
        raise
    except Exception as exc:
        logger.exception("office preview raised an unexpected %s -- degraded to a preview error", type(exc).__name__)
        raise OfficePreviewError("This file could not be previewed -- it may be corrupt.") from exc
