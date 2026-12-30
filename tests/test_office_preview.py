"""Office attachment preview: the parser, the route, and the gate.

Every fixture in this file is built with `zipfile` and hand-written OOXML
rather than with `openpyxl`/`python-docx`. That is not asceticism -- it is the
only way to write the hostile cases at all (a zip bomb, a part that declares a
DTD, a member that keeps going past the read cap are all things a well-behaved
writer will not produce), and it keeps the suite free of the dependencies
`moziwiki/office.py` exists in order not to take.

The shapes below were checked against real files first: `report.xlsx` written
by openpyxl (inline strings, no `sharedStrings.xml`) and `report.docx` written
by python-docx, plus the same workbook re-saved with cached formula values.
Both writers' shapes appear here, because a preview that only reads one of them
is a preview that works on the files the tests made and not on the files a
reader has.
"""

import lzma
import re
import tracemalloc
import zipfile
from html.parser import HTMLParser
from pathlib import Path

import pytest

from moziwiki import office, render, templating

#: Office files of the wiki this was written for. They are not in the repository.
_VAULT = Path(__file__).resolve().parent.parent / "wiki_data" / "attachments"
_LEDGER = _VAULT / "2026-집행원장.xlsx"
needs_vault = pytest.mark.skipif(not _LEDGER.is_file(), reason=f"no {_LEDGER.name}: this is not that wiki")

#: The template directory, for the tests that assert on a stylesheet or a
#: script as a FILE -- a comment pointing at the wrong file, or a rule the
#: fragment silently inherits from the other stylesheet, is a bug here.
_CHUNK = office._CHUNK_BYTES

_TEMPLATES = Path(__file__).resolve().parent.parent / "src" / "moziwiki" / "moziwiki" / "templates"

# -- fixture builders ----------------------------------------------------------

_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
)
_WORKBOOK_HEAD = '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheets>'
_SHEET_NS = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_REL_NS = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'
_R_NS = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
_W_NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
)


def _xlsx(path: Path, sheets, *, shared=None, styles=None, extra=None) -> Path:
    """`sheets` is `[(name, sheet-xml-body)]`; the body goes inside `<worksheet>`."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        entries = "".join(
            f'<sheet {_R_NS} name="{name}" sheetId="{index}" r:id="rId{index}"/>'
            for index, (name, _body) in enumerate(sheets, start=1)
        )
        archive.writestr("xl/workbook.xml", f"{_WORKBOOK_HEAD}{entries}</sheets></workbook>")
        relationships = "".join(
            f'<Relationship Id="rId{index}" Target="worksheets/sheet{index}.xml"/>'
            for index in range(1, len(sheets) + 1)
        )
        archive.writestr("xl/_rels/workbook.xml.rels", f"<Relationships {_REL_NS}>{relationships}</Relationships>")
        for index, (_name, body) in enumerate(sheets, start=1):
            archive.writestr(f"xl/worksheets/sheet{index}.xml", f"<worksheet {_SHEET_NS}>{body}</worksheet>")
        if shared is not None:
            items = "".join(f"<si><t>{text}</t></si>" for text in shared)
            archive.writestr("xl/sharedStrings.xml", f"<sst {_SHEET_NS}>{items}</sst>")
        if styles is not None:
            archive.writestr("xl/styles.xml", styles)
        for name, data in (extra or {}).items():
            archive.writestr(name, data)
    return path


def _rows(*rows: str) -> str:
    return f"<sheetData>{''.join(rows)}</sheetData>"


def _docx(path: Path, body: str, *, extra=None) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        archive.writestr("word/document.xml", f"<w:document {_W_NS}><w:body>{body}</w:body></w:document>")
        for name, data in (extra or {}).items():
            archive.writestr(name, data)
    return path


def _paragraph(text: str, *, style: str = "", bold: bool = False) -> str:
    properties = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    run_properties = "<w:rPr><w:b/></w:rPr>" if bold else ""
    return f"<w:p>{properties}<w:r>{run_properties}<w:t>{text}</w:t></w:r></w:p>"


#: `cellXfs` with four entries: plain, a built-in date format, a percent
#: format, and one whose font is bold. Indexes here are what a cell's `s`
#: attribute means, which is the thing `_format_kinds()` has to get right.
_STYLES = (
    f"<styleSheet {_SHEET_NS}>"
    '<fonts count="2"><font/><font><b/></font></fonts>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0"/></cellStyleXfs>'
    '<cellXfs count="4">'
    '<xf numFmtId="0" fontId="0"/>'
    '<xf numFmtId="14" fontId="0"/>'
    '<xf numFmtId="9" fontId="0"/>'
    '<xf numFmtId="0" fontId="1"/>'
    "</cellXfs></styleSheet>"
)


def _column_name(index: int) -> str:
    """0 -> `A`, 26 -> `AA`. Spreadsheet column letters, for the fixtures that
    have to be exactly as wide as a cap."""
    name = ""
    while True:
        name = chr(ord("A") + index % 26) + name
        index = index // 26 - 1
        if index < 0:
            return name


def _wide_row(count: int) -> str:
    cells = "".join(
        f'<c r="{_column_name(index)}1" t="inlineStr"><is><t>c{index}</t></is></c>' for index in range(count)
    )
    return f'<row r="1">{cells}</row>'


def _vault(client_root: Path, *files: tuple[str, Path]) -> None:
    """Copies built fixtures into the `client` fixture's vault root."""
    (client_root / "attachments").mkdir(parents=True, exist_ok=True)
    for name, source in files:
        (client_root / "attachments" / name).write_bytes(source.read_bytes())


# -- XSS: the requirement this whole design exists to satisfy -------------------


def test_a_hostile_spreadsheet_cell_renders_as_visible_text(client, tmp_path):
    """A cell whose literal text is `<script>alert(1)</script>` must arrive as
    TEXT, not as an element, and this asserts on the bytes the route actually
    answers rather than on the shape of the code that produced them.

    It holds because `office.py` returns a `str` and `_macros.html` interpolates
    it with autoescaping on. Build that `<td>` with an f-string in Python
    instead -- which is what "views pass data, never HTML" forbids -- and this
    test is what fails.
    """
    source = _xlsx(
        tmp_path / "hostile.xlsx",
        [
            (
                "Sheet1",
                _rows(
                    '<row r="1"><c r="A1" t="inlineStr"><is><t>&lt;script&gt;alert(1)&lt;/script&gt;</t></is></c></row>'
                ),
            )
        ],
    )
    _vault(tmp_path / "wiki", ("hostile.xlsx", source))

    body = client.get("/assets/attachments/hostile.xlsx/preview").text

    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "<script>" not in body


def test_a_hostile_word_run_renders_as_visible_text(client, tmp_path):
    """The `.docx` half of the same requirement. The run's own text carries the
    payload; an `<img src=x onerror=...>` is included as well because it is the
    shape that needs no `<script>` tag to fire, and is what an HTML-emitting
    converter leaks through an attribute."""
    source = _docx(
        tmp_path / "hostile.docx",
        _paragraph("&lt;script&gt;alert(1)&lt;/script&gt; &lt;img src=x onerror=alert(2)&gt;"),
    )
    _vault(tmp_path / "wiki", ("hostile.docx", source))

    body = client.get("/assets/attachments/hostile.docx/preview").text

    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "&lt;img src=x onerror=alert(2)&gt;" in body
    assert "<script>" not in body
    assert "onerror" not in body.replace("onerror=alert(2)&gt;", "")


def test_a_word_hyperlink_target_never_reaches_the_output(client, tmp_path):
    """`javascript:` in a Word hyperlink relationship is a working same-origin
    XSS in every converter that renders the link as an anchor. `office.py`
    resolves no relationship at all and emits the link TEXT, so the target has
    nowhere to go -- asserted on the response rather than argued."""
    source = _docx(
        tmp_path / "link.docx",
        '<w:p><w:hyperlink r:id="rId9"><w:r><w:t>CLICK ME</w:t></w:r></w:hyperlink></w:p>',
        extra={
            "word/_rels/document.xml.rels": (
                f"<Relationships {_REL_NS}>"
                '<Relationship Id="rId9" Target="javascript:alert(document.domain)" TargetMode="External"/>'
                "</Relationships>"
            )
        },
    )
    _vault(tmp_path / "wiki", ("link.docx", source))

    body = client.get("/assets/attachments/link.docx/preview").text

    assert "CLICK ME" in body
    assert "javascript:" not in body
    assert "<a " not in body


def test_an_attachment_name_full_of_markup_is_escaped_in_the_page(client, tmp_path):
    """The other string a reader can choose: the FILENAME, which reaches both
    the embed anchor and the dialog title. Vault paths are near-unrestricted in
    which characters they may contain, which is the same property
    `json_for_script()` exists for."""
    name = "<img src=x onerror=alert(1)>.xlsx"
    source = _xlsx(tmp_path / "named.xlsx", [("S", _rows())])
    _vault(tmp_path / "wiki", (name, source))
    (tmp_path / "wiki" / "Page.md").write_text(f"# P\n\n![[{name}]]\n", encoding="utf-8")

    page = client.get("/wiki/Page.md").text

    assert "&lt;img src=x onerror=alert(1)&gt;.xlsx" in page
    assert "<img src=x onerror=alert(1)>" not in page


#: Every spelling of an unescaped-HTML sink a `templates/js/*.js` file could
#: use. `=` and not `==`/`===`: a comparison against `innerHTML` is a READ.
#: Shared by the guard below and by the table that tests the pattern itself,
#: because a regex that matches nothing passes `found == declared` in silence.
_HTML_SINKS = re.compile(
    r"\.(innerHTML|outerHTML|srcdoc)\s*(?:\+=|=(?!=))"
    r"|\[\s*[\"'](innerHTML|outerHTML|srcdoc)[\"']\s*\]\s*(?:\+=|=(?!=))"
    r"|\.(insertAdjacentHTML)\s*\("
    r"|(document\.writeln|document\.write)\s*\("
)


def test_every_html_sink_in_the_page_scripts_is_declared():
    """The JS half of the trust boundary `test_every_markup_call_is_a_declared_
    trust_boundary` enforces for Python.

    That guard walks `moziwiki/**/*.py` for unescaped-markup constructors, and
    `test_every_safe_filter_in_a_template_is_argued_for` covers the template
    half -- but an `innerHTML =` inside `templates/js/*.js` is neither, and it
    puts a string into the page unescaped exactly as the other two do. This
    feature adds the first one in the codebase, so it adds the guard with it
    rather than leaving the third boundary to review.

    An allowlist of ONE line, keyed on the file and the sink, and requiring a
    `// XSS` comment in the same file: a second sink -- or the same one moved
    somewhere with no argument attached -- fails here.

    **Every spelling of a sink, not one spelling of every sink.** The first
    pattern named four sinks in one alternation and required a following `=`
    for all of them, which meant it could see exactly two of the forms anybody
    writes:

    * `insertAdjacentHTML` matched only as `x.insertAdjacentHTML = ...`, an
      assignment nobody writes; the real call form matched nothing at all;
    * `el.innerHTML += x` -- the commonest form of the sink this test is named
      for -- puts a `+` where the pattern wants an `=`;
    * `el["innerHTML"] = x` is the same property under bracket notation;
    * `document.writeln(` was not named beside `document.write(`.

    Each of those also escaped the `// XSS` requirement, because that check
    only fires for a file already in `found`. So a new script that wrote
    fetched HTML into the page through `insertAdjacentHTML` passed this guard
    in silence -- the exact hole it exists to close, one method name over.
    """
    scripts = Path(__file__).resolve().parent.parent / "src" / "moziwiki" / "moziwiki" / "templates" / "js"
    declared = {("office_preview.js", "innerHTML"), ("editor.js", "innerHTML")}

    found = set()
    for script in sorted(scripts.glob("*.js")):
        text = script.read_text(encoding="utf-8")
        # Comments are where the argument lives, so a comment naming the sink
        # is not itself a use of it.
        code = re.sub(r"//[^\n]*", "", text)
        for match in _HTML_SINKS.finditer(code):
            found.add((script.name, next(group for group in match.groups() if group)))
        if any(name == script.name for name, _sink in found) and "XSS" not in text:
            pytest.fail(f"{script.name} writes HTML into the DOM with no XSS argument in the file")

    assert found == declared, found


@pytest.mark.parametrize(
    "line",
    [
        "node.innerHTML = fetched;",
        "node.innerHTML += fetched;",
        'node["innerHTML"] = fetched;',
        "node.outerHTML = fetched;",
        'node.insertAdjacentHTML("beforeend", fetched);',
        "document.write(fetched);",
        "document.writeln(fetched);",
        "frame.srcdoc = fetched;",
    ],
)
def test_the_html_sink_pattern_sees_every_spelling_it_names(line):
    """The guard above is a regex over source text, so the only thing that can
    be tested about it is what it MATCHES -- and for four of these it matched
    nothing at all.

    Kept as a table rather than folded into the guard, because the guard's own
    assertion is `found == declared` and a pattern that sees nothing passes it.
    """
    assert _HTML_SINKS.search(line), line
    # And a READ of the same property is not a write.
    assert not _HTML_SINKS.search("if (node.innerHTML === fetched) return;")


# -- hostile input -------------------------------------------------------------


def test_a_part_that_declares_a_dtd_is_refused_before_it_is_parsed(tmp_path):
    """XXE and billion-laughs both need a DTD, and OOXML never has one. The
    canary file is not read, the entity is not expanded, and the reader is told
    the file was refused rather than shown a blank sheet."""
    canary = tmp_path / "SECRET.txt"
    canary.write_text("TOP-SECRET-CANARY", encoding="utf-8")
    doctype = f'<!DOCTYPE worksheet [<!ENTITY xxe SYSTEM "file://{canary}">]>'
    source = _xlsx(
        tmp_path / "xxe.xlsx",
        [("S", _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>&xxe;</t></is></c></row>'))],
    )
    # Rewritten after the fact: `_xlsx` cannot emit a DOCTYPE, which is the
    # point of the guard.
    _rewrite_member(source, "xl/worksheets/sheet1.xml", lambda xml: doctype + xml)

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "document type" in str(error.value)
    assert "TOP-SECRET-CANARY" not in str(error.value)


def test_a_billion_laughs_is_refused_by_the_same_guard(tmp_path):
    """Not left to libexpat's amplification limit: measured, that limit fires
    only after ~200 MB of peak RSS in the one process that serves the wiki.

    Asserts on the MESSAGE, not just on the exception. Removing the DTD scan
    leaves this input still raising -- expat's own limit catches it -- so a
    bare `pytest.raises` would pass with the guard gone and pin nothing.
    Verified by mutation: with the scan disabled the exception arrives from
    the parse-error branch instead, and the wording is what tells them
    apart."""
    entities = "".join(
        f'<!ENTITY lol{index} "&lol{index - 1};&lol{index - 1};&lol{index - 1};">' for index in range(1, 10)
    )
    doctype = f'<!DOCTYPE worksheet [<!ENTITY lol "LOL">{entities}]>'
    source = _docx(tmp_path / "laughs.docx", _paragraph("&lol9;"))
    _rewrite_member(source, "word/document.xml", lambda xml: doctype + xml)

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "document type" in str(error.value)


def test_a_dtd_that_declares_no_entity_is_refused_too(tmp_path):
    """The member of `_DTD_TOKENS` that no other fixture exercises.

    Every DOCTYPE fixture in this file carries an internal subset with an
    `<!ENTITY` in it, so `b"<!entity"` alone caught all of them and
    `b"<!doctype"` was never the token that decided: deleting it left the full
    suite green. The direction that matters has no entity at all -- a DTD that
    points somewhere -- and `b"<!doctype"` is the only thing that sees it. The
    mirror mutation is an equivalent mutant, since an `<!ENTITY` is legal only
    inside a `<!DOCTYPE` internal subset, so the asymmetry is the point: one
    member is load-bearing and was untested, the other is redundant.

    `ET` does not fetch an external DTD today, so what this pins is the guard
    `_XmlPart`'s docstring claims -- all three DTD attacks refused before expat
    sees the part -- rather than a live fetch.
    """
    source = _docx(tmp_path / "externaldtd.docx", _paragraph("hi"))
    _rewrite_member(
        source,
        "word/document.xml",
        lambda xml: '<!DOCTYPE w:document SYSTEM "http://127.0.0.1:9/evil.dtd">' + xml,
    )

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "document type" in str(error.value)


def test_a_dtd_in_a_utf16_part_is_refused_rather_than_read_straight_past(tmp_path):
    """The DTD guard is a scan over raw BYTES, so it is a guard only over bytes
    that spell its tokens in ASCII -- and expat picks the encoding of a part
    from that part's own first bytes, not from ours.

    Measured before the fix: this exact file previewed successfully and the run
    text came back as the EXPANDED entity value, while the identical payload in
    UTF-8 was refused. Every OOXML writer emits UTF-8, so the guard is "UTF-8 or
    no preview" rather than a second decoder kept in agreement with expat's.
    """
    source = _docx(tmp_path / "utf16.docx", _paragraph("&hi;"))
    _rewrite_member(
        source,
        "word/document.xml",
        lambda xml: (
            b"\xff\xfe"
            + (
                '<?xml version="1.0" encoding="UTF-16"?>'
                '<!DOCTYPE w:document [<!ENTITY hi "EXPANDED-ENTITY-VALUE">]>' + xml
            ).encode("utf-16-le")
        ),
    )

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "text encoding" in str(error.value)


def test_a_utf16_part_with_no_bom_and_no_declaration_is_refused_too(tmp_path):
    """The same guard, at the one spelling the signature table could not see.

    `_NON_UTF8_SIGNATURES` caught BOM-less UTF-32 from the FIRST character
    being `<` and BOM-less UTF-16 only from the first TWO being `<?` -- i.e.
    only a document that opens with an XML declaration, which is optional in a
    well-formed document. Expat auto-detects UTF-16 from the `<`+NUL pair
    alone, so this file (no BOM, no declaration, straight into `<!DOCTYPE`)
    matched no signature, carried no ASCII `encoding=` line, and spelled its
    DTD tokens in bytes `_DTD_TOKENS` cannot see: all three of guard #2's
    layers blind at once. Verified against the unfixed table by feeding the
    same bytes to `ET.XMLPullParser` directly -- it parses, and `&hi;` comes
    back expanded.
    """
    source = _docx(tmp_path / "utf16bare.docx", _paragraph("&hi;"))
    _rewrite_member(
        source,
        "word/document.xml",
        lambda xml: ('<!DOCTYPE w:document [<!ENTITY hi "EXPANDED-ENTITY-VALUE">]>' + xml).encode("utf-16-le"),
    )

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "text encoding" in str(error.value)


#: What reading a workbook's index parts may allocate. Stated against
#: `_MEMBER_BYTE_LIMIT` and NOT against `_INDEX_BYTE_LIMIT`, which is the whole
#: point: a ceiling written as a multiple of the bound under test moves when
#: that bound moves and pins nothing. 1.5x the general member limit is the same
#: number `_DOCUMENT_COST_CEILING` uses, and both halves of the fix clear it by
#: a wide margin -- measured on the shape below: 97.8 MB with the part
#: materialised whole under `_MEMBER_BYTE_LIMIT`, 23.4 MB streamed under the
#: same limit, 4.08 MB streamed under `_INDEX_BYTE_LIMIT`.
_INDEX_COST_CEILING = 3 * office._MEMBER_BYTE_LIMIT // 2


def test_a_workbooks_index_parts_are_read_under_their_own_ceiling(tmp_path):
    """The four parts no display budget reaches, bounded where they are read.

    `_read_sheet()` streams and stops early; `xl/sharedStrings.xml`,
    `xl/styles.xml`, `xl/workbook.xml` and its `.rels` went through
    `_read_capped()` straight into `_elements()` -- the whole ElementTree
    materialised -- before a single cell budget was consulted. (The shared
    table streams now, so what bounds it is the limit and not that function;
    the other three still take that route.) Measured on the unfixed module: a
    13,565-byte workbook whose sheet holds ONE cell and whose shared table
    decompresses to 4 MiB of `<si>` took `office.preview()` 0.953 s and a 97.8
    MB allocation peak to render that cell.

    Priced in allocated bytes rather than timed, for the reason clause (6) of
    the document invariant is: a ceiling fails, a stopwatch flakes.
    """
    source = _xlsx(
        tmp_path / "index.xlsx",
        [("S", _rows('<row r="1"><c r="A1"><v>1</v></c></row>'))],
        shared=["x"] * 300_000,
    )

    preview = None

    def read():
        nonlocal preview
        preview = office.preview(source)

    peak = _peak_bytes(read)

    assert preview.sheets[0].rows[0].cells[0].text == "1"
    assert peak <= _INDEX_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte file"
    # And the cells that lost their string are not left to be read as data.
    assert [note for note in preview.notes if "stores more text than a preview reads" in note], preview.notes


def test_a_dtd_split_across_a_chunk_boundary_is_still_refused(tmp_path):
    """The other half of the same "a scan sees what it is shown" problem: the
    streaming walkers feed 64 KiB at a time and the scan ran per chunk, so
    `<!DOCTYPE` placed across offset 65536 -- with its `<!ENTITY` across 131072,
    both legal inside the internal subset -- was never seen whole and the
    entity expanded (measured: the preview read back `STRADDLED-ENTITY-EXPANDED`).
    """
    chunk = 64 * 1024
    opening = "<!DOCTYPE w:document ["
    entity = '<!ENTITY x "STRADDLED-ENTITY-EXPANDED">'

    def straddle(xml: str) -> str:
        # A comment ending four bytes before each boundary puts the token that
        # follows it astride that boundary.
        head = "<!--" + "q" * (chunk - 4 - 7) + "-->" + opening
        pad = "<!--" + "e" * (2 * chunk - 4 - len(head) - 7) + "-->"
        return head + pad + entity + "]>" + xml

    source = _docx(tmp_path / "straddle.docx", _paragraph("&x;"))
    _rewrite_member(source, "word/document.xml", straddle)

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "document type" in str(error.value)


def test_a_merge_costs_the_window_this_preview_renders_not_the_range_it_declares():
    """`<mergeCell ref="A1:A1048576"/>` is what Excel writes when someone selects
    a column header and hits Merge & Center, and `_merge_map()` used to
    materialise one coordinate per cell the range DECLARES: 1,048,575 of them
    out of a one-kilobyte attachment, on an unauthenticated GET, in the one
    process that serves the wiki.

    Asserted as a memory ceiling rather than as a stopwatch, and this is the
    whole-column case rather than the whole-SHEET one (`A1:XFD1048576`, 17
    billion coordinates, measured at >2.4 GB of RSS and still climbing when the
    process was killed at 40 s) for a practical reason: a bomb that never
    returns hangs a suite instead of failing it. One column of it is 1,048,575
    coordinates -- about 100 MB of tuples, built in a fifth of a second, so a
    version that materialises them FAILS this rather than hanging it.

    It used to assert the exact `covered` SET this function returned. That set
    is gone: coverage is now derived in `_apply_merges()` from the spans it has
    really emitted, because a set of declared coordinates and a rendered table
    part company on any file whose merges overlap or whose rows are out of
    order. So the two halves left to pin are the ones that were always the
    point -- the area is COUNTED, never built, and it is priced at the window
    this preview renders rather than at the range the file declares.
    """
    rows = [(number, [office.Cell(text="one")]) for number in range(3)]
    elements, _capped = office._elements(
        f'<mergeCells {_SHEET_NS}><mergeCell ref="A1:A1048576"/></mergeCells>'.encode()
    )

    tracemalloc.start()
    try:
        spans = office._merge_map(elements, rows)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert spans == {(0, 0): (1048576, 1)}, "the anchor keeps the height the file declared; _apply_merges clamps it"
    assert peak < 1_000_000, f"{peak} bytes -- a merge cannot cost one allocation per cell it declares"
    # Priced at the window: three rendered rows x one column is 3 of a budget
    # of `len(rows) * _MAX_COLUMNS`, so three whole-column merges all fit.
    # Priced at the declared range, the first one alone is 1,048,576 and the
    # loop stops before honouring any of them.
    wide_rows = [(number, [office.Cell(text="one")] * 3) for number in range(3)]
    columns = "".join(f'<mergeCell ref="{letter}1:{letter}1048576"/>' for letter in "ABC")
    every_column, _more = office._elements(f"<mergeCells {_SHEET_NS}>{columns}</mergeCells>".encode())

    assert set(office._merge_map(every_column, wide_rows)) == {(0, 0), (0, 1), (0, 2)}


def test_a_merge_reference_no_spreadsheet_could_hold_is_not_a_reference(tmp_path):
    """`_CELL_REF_RE` used to accept `[A-Za-z]+[0-9]+`, and both halves reached
    an arithmetic that a hostile file chooses the cost of: `int()` refuses a
    string of more than 4,300 digits (an unhandled `ValueError` out of the
    route), and `_column_index()` is quadratic in the letters (18.5 s for
    400,000 of them). `XFD1048576` is the last cell Excel has; past that a
    reference is not one, and the caller already knew what to do with that."""
    body = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>one</t></is></c></row>') + (
        f'<mergeCells count="1"><mergeCell ref="A1:B{"9" * 5000}"/></mergeCells>'
    )
    source = _xlsx(tmp_path / "hugeref.xlsx", [("S", body)])

    (row,) = office.preview(source).sheets[0].rows

    assert [(cell.text, cell.colspan) for cell in row.cells] == [("one", 1)]


def test_a_cell_value_that_is_not_a_finite_number_shows_what_the_file_stored(tmp_path):
    """`float()` accepts `1e999` and `nan` and answers `inf`/`nan`, which the
    `int(value)` inside `_plain_number()` then refuses -- `OverflowError` and
    `ValueError`, unhandled, out of a route whose contract is 200-with-a-reason.
    A `<v>` element is two dozen bytes."""
    body = _rows('<row r="1"><c r="A1"><v>1e999</v></c><c r="B1"><v>nan</v></c><c r="C1"><v>-1e999</v></c></row>')
    source = _xlsx(tmp_path / "notanumber.xlsx", [("S", body)])

    (row,) = office.preview(source).sheets[0].rows

    assert [cell.text for cell in row.cells] == ["1e999", "nan", "-1e999"]


def test_a_heading_style_that_only_looks_numeric_is_read_as_a_paragraph(client, tmp_path):
    """`str.isdigit()` is true for code points `int()` refuses (`"²"`, the
    Arabic-Indic digits), and `int()` itself refuses more than 4,300 of the ones
    it accepts. Gating a conversion on `isdigit()` turned a style NAME -- a
    string an attacker writes -- into a 500 from the preview route.

    Asserted through the route, because "always 200 when the file exists" is
    the promise this broke, and on the TEXT, because the block still has to
    arrive: degrading to a paragraph is the fix, degrading to nothing is not.
    """
    body = _paragraph("visible heading text", style="Heading\u00b2") + _paragraph(
        "second", style="Heading" + "9" * 5000
    )
    source = _docx(tmp_path / "crash.docx", body)
    _vault(tmp_path / "wiki", ("crash.docx", source))

    response = client.get("/assets/attachments/crash.docx/preview")

    assert response.status_code == 200
    assert "visible heading text" in response.text
    assert [block.kind for block in office.preview(source).blocks] == ["paragraph", "paragraph"]


def test_a_corrupt_deflate_stream_in_a_streamed_part_is_a_preview_error(tmp_path):
    """`zlib.error` is not an `OSError`, and the streaming walkers' `handle.read()`
    was not guarded at all -- so a member whose compressed bytes are damaged
    (an interrupted sync is enough; the zip's own structure is untouched)
    raised straight past every handler in `office.py`.

    The message is asserted, not just the type: with `zlib.error` dropped from
    the read-error list, `preview()`'s backstop still answers an
    `OfficePreviewError`, and only the wording tells the two apart.
    """
    body = "".join(
        f'<row r="{index}"><c r="A{index}" t="inlineStr"><is><t>v{index}</t></is></c></row>' for index in range(1, 50)
    )
    source = _xlsx(tmp_path / "torn.xlsx", [("S", _rows(body))])
    _corrupt_member_bytes(source, "xl/worksheets/sheet1.xml")

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "corrupt or password-protected" in str(error.value)


def test_an_unexpected_exception_type_still_leaves_the_reader_a_panel(client, tmp_path, monkeypatch):
    """The backstop, stated as the property it exists to hold: "every failure is
    an `OfficePreviewError`" was a claim about having enumerated every raising
    expression in this module correctly, and four separate ones say it was not.
    The next one is a bug either way; what it must not be is a 500 out of the
    one process that serves the whole wiki.

    Note what this can and cannot reach: injecting into `_read_row` proves the
    property for every site INSIDE the wrapped region, which for a long time
    was every site but one.
    `test_one_container_byte_the_zip_reader_refuses_is_a_panel_not_a_500` is
    the one that corrupts the container instead, and it is the test that would
    have caught `zipfile.ZipFile()` sitting outside the backstop."""
    source = _xlsx(
        tmp_path / "fine.xlsx", [("S", _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>hi</t></is></c></row>'))]
    )
    _vault(tmp_path / "wiki", ("fine.xlsx", source))

    def explode(*_args, **_kwargs):
        raise ZeroDivisionError("a bug that has not been written yet")

    monkeypatch.setattr(office, "_read_row", explode)

    response = client.get("/assets/attachments/fine.xlsx/preview")

    assert response.status_code == 200
    assert "could not be previewed" in response.text
    assert "can still be downloaded" in response.text


def test_a_zip_bomb_never_reaches_past_the_read_cap(tmp_path):
    """The guard that actually bounds this route, asserted by CONTENT rather
    than by a stopwatch: the sheet carries 8 MiB of padding and then a canary
    cell. If anything here read the member whole, the canary would be in the
    preview. It is not, because `_read_sheet` stops feeding the parser.

    Measured against the library route on a real bomb (2,094,003 bytes on disk
    declaring 2,147,503,226 uncompressed): `openpyxl` returns after 23.6 s and
    2.36 GB of RSS.
    """
    padding = "A" * (8 * 1024 * 1024)
    body = _rows(
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>{padding}</t></is></c></row>',
        '<row r="2"><c r="A2" t="inlineStr"><is><t>CANARY-PAST-THE-CAP</t></is></c></row>',
    )
    source = _xlsx(tmp_path / "bomb.xlsx", [("S", body)])

    preview = office.preview(source)

    assert "CANARY-PAST-THE-CAP" not in str(preview)
    assert preview.sheets[0].capped is True, "the 4 MiB member limit is what stopped this one"
    assert any("reading stopped after" in note for note in preview.notes)


def test_a_document_longer_than_the_block_cap_stops_and_says_so(tmp_path):
    """The `.docx` side of the same stop-early rule. 400,000 paragraphs
    compress to 79,933 bytes, which is what makes a block cap applied AFTER
    parsing worth nothing."""
    body = "".join(_paragraph(f"line {index}") for index in range(office._MAX_BLOCKS + 50))
    body += _paragraph("CANARY-PAST-THE-CAP")
    source = _docx(tmp_path / "long.docx", body)

    preview = office.preview(source)

    assert len(preview.blocks) == office._MAX_BLOCKS
    assert "CANARY-PAST-THE-CAP" not in str(preview)
    assert any("only the beginning" in note for note in preview.notes)


@pytest.mark.parametrize(
    ("name", "payload"),
    [
        ("plain.docx", b"this is plainly not a docx at all"),
        ("truncated.xlsx", b"PK\x03\x04" + b"\x00" * 200),
        ("empty.xlsx", b""),
    ],
)
def test_a_file_that_is_not_what_its_name_says_is_a_preview_error(tmp_path, name, payload):
    """A renamed export is the common case, not a contrived one. All three
    answer `OfficePreviewError`, which is what keeps a parse failure over an
    attacker-supplied file away from the 500 handler."""
    source = tmp_path / name
    source.write_bytes(payload)

    with pytest.raises(office.OfficePreviewError):
        office.preview(source)


@pytest.mark.parametrize("name", ["container.docx", "container.xlsx"])
def test_one_container_byte_the_zip_reader_refuses_is_a_panel_not_a_500(client, tmp_path, name):
    """The other half of "never a 500", and the half the named guard above
    cannot reach. `test_an_unexpected_exception_type_still_leaves_the_reader_a_panel`
    injects into `_read_row`, which is inside the wrapped region by
    construction; `zipfile.ZipFile(path)` was the one statement OUTSIDE it,
    carrying its own three-type tuple. `NotImplementedError` -- raised by
    `_RealGetContents` for a `version needed to extract` byte over 63 -- was in
    neither, so ONE byte of the central directory was an uncaught exception out
    of an unauthenticated GET, with the suite green at 2,058 passed.

    The three payloads next door are not zips at all, so nothing in the suite
    fed a well-formed container with a hostile field. This does, and asserts on
    the ROUTE, because a panel plus a working download button is the contract.
    """
    source = (
        _docx(tmp_path / name, _paragraph("hi"))
        if name.endswith(".docx")
        else _xlsx(tmp_path / name, [("S", _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>hi</t></is></c></row>'))])
    )
    _forge_extract_version(source, 64)
    _vault(tmp_path / "wiki", (name, source))

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "not a readable Office file" in str(error.value)
    response = client.get(f"/assets/attachments/{name}/preview")
    assert response.status_code == 200
    assert "can still be downloaded" in response.text


def test_a_member_this_zip_can_open_but_not_decompress_says_so(tmp_path):
    """`_MEMBER_READ_ERRORS` exists because `zlib.error` is not an `OSError`.
    `lzma.LZMAError` is not either -- it derives from `Exception` directly --
    and `zipfile` decompresses ZIP_LZMA (method 14) members through `lzma`, so
    a corrupt one escaped both readers into `preview()`'s backstop: a full
    traceback logged per unauthenticated GET and the least informative of this
    module's sentences shown to the reader.

    The message is what tells the fix from the backstop: the backstop says
    "could not be previewed", the mapped handler says "could not be read".
    """
    source = _lzma_docx(tmp_path / "lzma.docx", _paragraph("hi") * 50)
    _corrupt_member_bytes(source, "word/document.xml")

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "could not be read -- it may be corrupt or password-protected" in str(error.value)
    assert isinstance(error.value.__cause__, lzma.LZMAError)


@pytest.mark.parametrize(
    ("name", "member"),
    [
        ("localname.docx", "word/document.xml"),
        ("localname.xlsx", "xl/sharedStrings.xml"),
        ("localname.xlsx", "xl/worksheets/sheet1.xml"),
    ],
)
def test_a_local_header_filename_that_is_not_utf8_says_so(tmp_path, name, member):
    """`_read_document`, `_shared_strings` and `_read_sheet` each hand-wrote
    `(KeyError, zipfile.BadZipFile, OSError, RuntimeError)` rather than
    spreading `_MEMBER_READ_ERRORS`, and the `ValueError` that copy dropped is
    reachable: `ZipFile.open()` decodes the LOCAL header's filename as UTF-8
    whenever THAT header's flag bit 11 is set, before it compares the name
    against the central directory's. `_read_capped`, the one open site that
    used the constant, handled the identical file correctly.

    Asserted per site, because the bug was per site -- and on the message,
    since the backstop answers an `OfficePreviewError` too.
    """
    source = (
        _docx(tmp_path / name, _paragraph("hi"))
        if name.endswith(".docx")
        else _xlsx(
            tmp_path / name,
            [("S", _rows('<row r="1"><c r="A1" t="s"><v>0</v></c></row>'))],
            shared=["hi"],
        )
    )
    _forge_local_header_name(source, member)

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "could not be read -- it may be corrupt." in str(error.value)
    assert isinstance(error.value.__cause__, UnicodeDecodeError)


def test_a_preview_error_never_names_a_filesystem_path(tmp_path):
    """Reader-facing text, and this branch's own recent history includes
    stopping a 500 from handing out the server's filesystem layout."""
    source = tmp_path / "renamed.xlsx"
    source.write_bytes(b"not a zip")

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert str(tmp_path) not in str(error.value)
    assert "/" not in str(error.value)


# -- fidelity ------------------------------------------------------------------


def test_merged_cells_are_keyed_by_row_number_not_row_position(tmp_path):
    """A worksheet's rows are SPARSE -- Excel writes no element for an empty
    row -- so the third `<row>` in the file can be row 9. An earlier version
    keyed merges by list position and put `A9:B9`'s span three rows below the
    row the file actually merged, on a cell that had nothing to do with it."""
    body = (
        _rows(
            '<row r="1"><c r="A1" t="inlineStr"><is><t>top</t></is></c></row>',
            '<row r="9"><c r="A9" t="inlineStr"><is><t>merged</t></is></c>'
            '<c r="B9" t="inlineStr"><is><t>covered</t></is></c></row>',
        )
        + '<mergeCells count="1"><mergeCell ref="A9:B9"/></mergeCells>'
    )
    source = _xlsx(tmp_path / "merge.xlsx", [("S", body)])

    rows = office.preview(source).sheets[0].rows

    assert [cell.text for cell in rows[0].cells] == ["top"]
    assert rows[0].cells[0].colspan == 1, "the first row is not the merged one"
    assert [(cell.text, cell.colspan) for cell in rows[1].cells] == [("merged", 2)]
    assert [row.number for row in rows] == [1, 9], "the gutter carries the file's own row numbers"
    assert [row.padding for row in rows] == [1, 0], "row 1 is one column short of the sheet's width"


def test_a_rowspan_is_clamped_to_the_rows_actually_rendered(tmp_path):
    """A merge covering a row this preview did not render would otherwise
    stretch the table past its own last row."""
    body = (
        _rows(
            '<row r="1"><c r="A1" t="inlineStr"><is><t>tall</t></is></c></row>',
        )
        + '<mergeCells count="1"><mergeCell ref="A1:A4"/></mergeCells>'
    )
    source = _xlsx(tmp_path / "tall.xlsx", [("S", body)])

    (row,) = office.preview(source).sheets[0].rows

    assert row.cells[0].rowspan == 1


def test_a_merge_whose_anchor_row_is_missing_does_not_delete_a_cell(tmp_path):
    """`covered` cells were dropped unconditionally while the anchor that was
    supposed to carry the span was only emitted if its own row rendered. A
    merge starting on a row the file has no `<row>` element for therefore
    deleted a cell from a DIFFERENT row and shifted the rest left -- real
    values under the wrong headers, and nothing in `notes` to say so, which is
    the one failure this module's own policy exists to prevent.

    The sibling of `test_merged_cells_are_keyed_by_row_number_not_row_position`,
    which passes either way: it never exercises an anchor that is absent.
    """
    body = (
        _rows(
            '<row r="1"><c r="A1" t="inlineStr"><is><t>one</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>two</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>three</t></is></c></row>',
            '<row r="3"><c r="A3" t="inlineStr"><is><t>x</t></is></c>'
            '<c r="B3" t="inlineStr"><is><t>y</t></is></c>'
            '<c r="C3" t="inlineStr"><is><t>z</t></is></c></row>',
        )
        + '<mergeCells count="1"><mergeCell ref="A2:A4"/></mergeCells>'
    )
    source = _xlsx(tmp_path / "ghost.xlsx", [("S", body)])

    rows = office.preview(source).sheets[0].rows

    assert [[cell.text for cell in row.cells] for row in rows] == [["one", "two", "three"], ["x", "y", "z"]]


def test_a_sheet_as_wide_as_the_cap_is_not_reported_as_truncated(tmp_path):
    """The note was inferred from `len(row) >= _MAX_COLUMNS`, and `_read_row()`
    stops BEFORE appending -- so a row of exactly 30 columns, every one of them
    rendered, was told "Only the first 30 columns of a wide sheet are shown."
    `notes` is this feature's honesty mechanism; an entry in it that is false
    costs more than the same off-by-one would anywhere else.

    Both directions, so the note cannot pass by never appearing.
    """
    exact = _xlsx(tmp_path / "exact.xlsx", [("S", _rows(_wide_row(office._MAX_COLUMNS)))])
    over = _xlsx(tmp_path / "over.xlsx", [("S", _rows(_wide_row(office._MAX_COLUMNS + 1)))])

    exact_preview, over_preview = office.preview(exact), office.preview(over)

    assert len(exact_preview.sheets[0].rows[0].cells) == office._MAX_COLUMNS
    assert not [note for note in exact_preview.notes if "columns" in note]
    assert len(over_preview.sheets[0].rows[0].cells) == office._MAX_COLUMNS
    assert [note for note in over_preview.notes if "columns" in note]


def test_a_document_that_is_only_a_picture_is_told_that_it_has_pictures(tmp_path):
    """A scan is an ordinary thing to find in a vault, and "No readable text
    could be found in this document." on its own says the file is empty, which
    is false. `_media_note()` already held the true half -- it was just on the
    success path, which a document with no blocks never reaches."""
    source = _docx(
        tmp_path / "scan.docx",
        "<w:p><w:r><w:drawing/></w:r></w:p>",
        extra={"word/media/image1.png": b"\x89PNG", "word/media/image2.png": b"\x89PNG"},
    )

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "No readable text" in str(error.value)
    assert "2 embedded images are not shown." in str(error.value)


def test_a_date_cell_is_shown_as_a_date_not_as_a_serial(tmp_path):
    """`46260` is not an approximation of `2026-08-26`, it is a different
    fact. Percent gets the same treatment for the same reason; currency
    deliberately does not, and `notes` says so.

    The third cell is the plain number, and it is here because it used to come
    out as `1.23457e+06`: `_plain_number()` formatted with a bare `%g`, whose
    default precision is SIX significant digits, under its own comment saying
    it rounded nothing and under a reader-facing note promising "full
    precision"."""
    body = _rows(
        '<row r="1"><c r="A1" s="1"><v>46260</v></c>'
        '<c r="B1" s="2"><v>0.4237</v></c>'
        '<c r="C1"><v>1234567.891</v></c>'
        '<c r="D1"><v>100000.25</v></c></row>'
    )
    source = _xlsx(tmp_path / "formats.xlsx", [("S", body)], styles=_STYLES)

    (row,) = office.preview(source).sheets[0].rows

    assert [cell.text for cell in row.cells] == ["2026-08-26", "42.37%", "1234567.891", "100000.25"]
    assert all(cell.numeric for cell in row.cells)


def test_a_formula_cell_with_no_cached_value_is_blank_and_the_notes_say_why(tmp_path):
    """openpyxl and plenty of other exporters write no cached value. Showing
    `=SUM(B4:C4)` to a reader would be worse than showing nothing; showing
    nothing without saying so would be worse than both."""
    body = _rows('<row r="1"><c r="A1"><f>SUM(B1:C1)</f><v></v></c></row>')
    source = _xlsx(tmp_path / "formula.xlsx", [("S", body)])

    preview = office.preview(source)

    assert preview.sheets[0].rows[0].cells[0].text == ""
    assert any("formula cell" in note for note in preview.notes)


def test_both_shared_and_inline_strings_are_read(tmp_path):
    """Excel writes a shared-string table; openpyxl writes inline strings. A
    preview that reads one shape works on the files the tests made and not on
    the files a reader has."""
    body = _rows(
        '<row r="1"><c r="A1" t="s"><v>1</v></c>'
        '<c r="B1" t="inlineStr"><is><t>inline</t></is></c>'
        '<c r="C1" t="b"><v>1</v></c>'
        '<c r="D1" t="e"><f>1/0</f><v>#DIV/0!</v></c></row>'
    )
    source = _xlsx(tmp_path / "strings.xlsx", [("S", body)], shared=["unused", "shared"])

    (row,) = office.preview(source).sheets[0].rows

    assert [cell.text for cell in row.cells] == ["shared", "inline", "TRUE", "#DIV/0!"]


def test_sheet_order_follows_the_workbook_not_the_part_numbering(tmp_path):
    """Tab order and `sheetN.xml` numbering are independent, and the names
    come from the workbook part while the cells come from the relationship
    target -- getting one from each is how a preview labels the wrong sheet."""
    source = _xlsx(
        tmp_path / "two.xlsx",
        [
            ("매출요약", _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>first</t></is></c></row>')),
            ("Notes", _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>second</t></is></c></row>')),
        ],
    )

    sheets = office.preview(source).sheets

    assert [sheet.name for sheet in sheets] == ["매출요약", "Notes"]
    assert sheets[0].rows[0].cells[0].text == "first"


def test_a_document_keeps_headings_lists_tables_and_emphasis(tmp_path):
    """What a reader actually came for. Headings render subordinate to the
    page's own (`h3` for a Word `Heading 1`), a table stays a table, and bold
    survives -- the three things the markdown-conversion route measurably
    destroyed."""
    body = (
        _paragraph("설계 검토", style="Heading1")
        + _paragraph("intro ", bold=False)
        + "<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>bold</w:t></w:r>"
        "<w:r><w:rPr><w:i/></w:rPr><w:t>italic</w:t></w:r></w:p>"
        + _paragraph("a bullet", style="ListBullet")
        + '<w:tbl><w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>'
        "<w:p><w:r><w:t>wide</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    source = _docx(tmp_path / "doc.docx", body, extra={"word/media/image1.png": b"\x89PNG"})

    preview = office.preview(source)
    kinds = [block.kind for block in preview.blocks]

    # `list`, not `list-item`: a run of items is folded into one block whose
    # `items` are a real tree, so the macro can emit a real `<ul>`.
    assert kinds == ["heading", "paragraph", "paragraph", "list", "table"]
    assert preview.blocks[0].level == 1
    assert [(run.text, run.bold, run.italic) for run in preview.blocks[2].runs] == [
        ("bold", True, False),
        ("italic", False, True),
    ]
    assert [item.runs[0].text for item in preview.blocks[3].items] == ["a bullet"]
    assert preview.blocks[4].rows[0][0].colspan == 2
    assert any("embedded image" in note for note in preview.notes)


def test_an_embedded_image_is_counted_rather_than_silently_dropped(tmp_path):
    """Two images in `xl/media/` means a reader who can see them in Excel is
    told why they are not here. Counted off the zip's own member list, which is
    what makes the 13 MB `Pillow` dependency the library route needs for this
    unnecessary."""
    source = _xlsx(
        tmp_path / "pics.xlsx",
        [("S", _rows())],
        extra={"xl/media/image1.png": b"\x89PNG", "xl/media/image2.png": b"\x89PNG"},
    )

    notes = office.preview(source).notes

    assert "2 embedded images are not shown." in notes


# -- the HTTP surface ----------------------------------------------------------


def test_an_office_asset_is_served_as_an_attachment(client, tmp_path):
    """`Content-Disposition: attachment` is what makes the dialog's download
    button save the file rather than navigate to a page of binary."""
    source = _xlsx(tmp_path / "r.xlsx", [("S", _rows())])
    _vault(tmp_path / "wiki", ("r.xlsx", source))

    response = client.get("/assets/attachments/r.xlsx")

    assert response.status_code == 200
    assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''r.xlsx"
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")


def test_an_image_is_still_served_inline(client, tmp_path):
    """The half of the disposition decision that is easy to get wrong by
    generalising: `attachment` on an image would blank every `<img>` embed in
    the wiki, because that header is exactly the instruction not to render the
    response where it was requested."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "d.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    response = client.get("/assets/d.png")

    assert response.status_code == 200
    assert "content-disposition" not in response.headers


def test_a_korean_filename_survives_the_disposition_header(client, tmp_path):
    """Vault filenames here are substantially Korean and a bare `filename=` is
    US-ASCII-only (RFC 6266 §4.1). The percent-encoding is also what makes the
    header injection-proof -- see the CR/LF assertion below."""
    source = _xlsx(tmp_path / "k.xlsx", [("S", _rows())])
    _vault(tmp_path / "wiki", ("매출요약.xlsx", source))

    response = client.get("/assets/attachments/%EB%A7%A4%EC%B6%9C%EC%9A%94%EC%95%BD.xlsx")

    assert response.status_code == 200
    assert response.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''%EB%A7%A4%EC%B6%9C%EC%9A%94%EC%95%BD.xlsx"
    )


def test_a_filename_cannot_inject_a_header():
    """Belt on top of a brace, and worth stating which is which.

    The brace: `resolve_readable_path()` already rejects control characters,
    so a filename carrying a CR/LF cannot be requested through this route at
    all -- checked, the request 400s before any header is built. The belt is
    this helper, tested directly, because header construction and path
    validation are separate concerns and only one of them is this module's:
    a future caller that hands it a name from somewhere else must not be able
    to start a header line, or quietly break `filename=` parsing with a quote
    or a semicolon.
    """
    from moziwiki.routers.assets import _content_disposition  # noqa: PLC0415

    header = _content_disposition('a\r\nX-Evil: 1"; b;.xlsx')

    assert "\r" not in header and "\n" not in header
    assert header == "attachment; filename*=UTF-8''a%0D%0AX-Evil%3A%201%22%3B%20b%3B.xlsx"


def test_a_file_that_cannot_be_previewed_is_still_downloadable(client, tmp_path):
    """The requirement in one test: the preview says it cannot, with a 200 so
    the dialog has something to show, and the file itself still serves. The
    download button lives in the dialog shell rather than in this fragment, so
    it is present regardless of what this response says."""
    source = tmp_path / "broken.docx"
    source.write_bytes(b"definitely not a docx")
    _vault(tmp_path / "wiki", ("broken.docx", source))

    preview = client.get("/assets/attachments/broken.docx/preview")
    download = client.get("/assets/attachments/broken.docx")

    assert preview.status_code == 200
    assert "not a readable Office file" in preview.text
    assert "can still be downloaded" in preview.text
    assert download.status_code == 200
    assert download.content == b"definitely not a docx"


def test_the_download_link_is_rendered_in_the_shell_not_fetched_with_the_preview(client, tmp_path):
    """Structural half of the rule above. If the button lived in the fragment,
    every way the fetch can fail would also remove the only way to get the
    file -- which is the failure the requirement names."""
    source = _xlsx(tmp_path / "s.xlsx", [("S", _rows())])
    _vault(tmp_path / "wiki", ("s.xlsx", source))
    (tmp_path / "wiki" / "P.md").write_text("# P\n\n![[s.xlsx]]\n", encoding="utf-8")

    page = client.get("/wiki/P.md").text
    fragment = client.get("/assets/attachments/s.xlsx/preview").text

    assert 'class="office-preview-download"' in page
    assert "download" in page
    assert "office-preview-download" not in fragment


def test_preview_404s_for_a_kind_it_cannot_read(client, tmp_path):
    """The preview route's allowlist is the Office pair, not the whole
    embeddable set: `/assets/x.pdf/preview` has no meaning and must not become
    an existence oracle for files this route knows nothing about."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "r.pdf").write_bytes(b"%PDF-1.4")

    assert client.get("/assets/r.pdf/preview").status_code == 404
    assert client.get("/assets/missing.xlsx/preview").status_code == 404


def test_the_preview_route_does_not_shadow_a_real_asset_path(client, tmp_path):
    """Registration order: the greedy `{path:path}` would swallow `/preview`
    as part of the filename if the suffix route came second."""
    source = _xlsx(
        tmp_path / "p.xlsx", [("S", _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>hello</t></is></c></row>\''))]
    )
    _vault(tmp_path / "wiki", ("p.xlsx", source))

    assert "hello" in client.get("/assets/attachments/p.xlsx/preview").text
    assert client.get("/assets/attachments/p.xlsx").status_code == 200


# -- the gate ------------------------------------------------------------------


def test_a_page_without_an_office_attachment_does_not_ship_the_viewer(client, tmp_path):
    """The conditional-load rule `needs_mermaid`/`needs_katex` already state,
    applied to the third gated asset. What it saves is small; a rule applied
    only when the saving is large is not a rule."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "Plain.md").write_text("# Plain\n\nJust prose.\n", encoding="utf-8")

    page = client.get("/wiki/Plain.md").text

    assert 'id="office-preview"' not in page
    assert "showModal" not in page


def test_a_page_with_an_office_attachment_ships_the_viewer(client, tmp_path):
    """The other direction, so the gate cannot pass by never being true."""
    source = _xlsx(tmp_path / "g.xlsx", [("S", _rows())])
    _vault(tmp_path / "wiki", ("g.xlsx", source))
    (tmp_path / "wiki" / "Has.md").write_text("# Has\n\n![[g.xlsx]]\n", encoding="utf-8")

    page = client.get("/wiki/Has.md").text

    assert 'id="office-preview"' in page
    assert "showModal" in page


def test_a_bare_wikilink_to_an_attachment_is_still_a_page_link(client, tmp_path):
    """`[[report.xlsx]]` without the `!` stays what it has always been. Only
    the embed form checks the extension -- `markup.is_asset_embed`'s docstring
    is explicit that treating the plain form as an asset would disagree with
    what the reader sees, and nothing about Office files changes that."""
    source = _xlsx(tmp_path / "b.xlsx", [("S", _rows())])
    _vault(tmp_path / "wiki", ("b.xlsx", source))
    (tmp_path / "wiki" / "Bare.md").write_text("# Bare\n\n[[b.xlsx]]\n", encoding="utf-8")

    page = client.get("/wiki/Bare.md").text

    assert 'class="wikilink wikilink-new"' in page
    assert render.OFFICE_ATTACHMENT_MARKER not in page


def test_an_unresolved_office_embed_says_so_instead_of_looking_fine(client, tmp_path):
    """An `<img>` with no file shows a broken glyph; a LINK to a file that is
    not there looks exactly like one that is, until it is clicked. That puts
    Office attachments in the same bucket as recordings under §4.10 ④'s rule
    ("a silently empty gap is indistinguishable from content that simply isn't
    there"), not in the images-and-PDFs bucket."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "Gone.md").write_text("# Gone\n\n![[nowhere.xlsx]]\n", encoding="utf-8")

    page = client.get("/wiki/Gone.md").text

    assert "No such attachment: nowhere.xlsx" in page
    assert render.OFFICE_ATTACHMENT_MARKER not in page


def test_check_links_reports_a_missing_office_embed_as_an_asset(client):
    """The coupling §4.8 recorded, for the fifth kind: reporting
    `report.xlsx.md` would send an author off to write a page that must never
    exist, on a page that is already showing the file."""
    body = client.post("/check-links", json={"content": "![[report.xlsx]]\n"}).json()

    assert body["unresolved"] == []
    assert body["unresolved_assets"] == ["report.xlsx"]
    assert "report.xlsx.md" not in str(body)


# -- helpers -------------------------------------------------------------------


def _corrupt_member_bytes(archive_path: Path, member: str) -> None:
    """Damages one member's DEFLATE stream in place, leaving the zip structure
    intact -- what a half-finished sync leaves behind, and the only way to make
    `read()` raise `zlib.error` rather than `zipfile`'s own `BadZipFile`."""
    raw = bytearray(archive_path.read_bytes())
    with zipfile.ZipFile(archive_path) as archive:
        header = archive.getinfo(member).header_offset
    name_length = int.from_bytes(raw[header + 26 : header + 28], "little")
    extra_length = int.from_bytes(raw[header + 28 : header + 30], "little")
    data_at = header + 30 + name_length + extra_length
    for index in range(data_at + 5, data_at + 40):
        raw[index] ^= 0xFF
    archive_path.write_bytes(bytes(raw))


def _forge_extract_version(archive_path: Path, version: int) -> None:
    """Sets the first central-directory record's `version needed to extract`
    byte -- one byte, at CD offset +6. Word writes 20 there; anything above
    `zipfile.MAX_EXTRACT_VERSION` (63) makes `_RealGetContents` raise
    `NotImplementedError` out of the `ZipFile()` constructor itself, which is
    the one raising site no monkeypatch of a reader function can reach."""
    raw = bytearray(archive_path.read_bytes())
    record = raw.find(b"PK\x01\x02")
    assert record != -1, "no central directory in the fixture"
    raw[record + 6] = version
    archive_path.write_bytes(bytes(raw))


def _forge_local_header_name(archive_path: Path, member: str) -> None:
    """Makes one member's LOCAL header claim a UTF-8 name (flag bit 11) whose
    bytes are not UTF-8, leaving the central directory correct so the member
    is still found. `ZipFile.open()` decodes that name before it compares the
    two, so the open itself raises `UnicodeDecodeError` -- a `ValueError`, and
    the type the three hand-written `archive.open()` tuples used to drop."""
    raw = bytearray(archive_path.read_bytes())
    with zipfile.ZipFile(archive_path) as archive:
        header = archive.getinfo(member).header_offset
    name_length = int.from_bytes(raw[header + 26 : header + 28], "little")
    flags = int.from_bytes(raw[header + 6 : header + 8], "little") | 0x800
    raw[header + 6 : header + 8] = flags.to_bytes(2, "little")
    raw[header + 30 : header + 30 + name_length] = b"\xff" * name_length
    archive_path.write_bytes(bytes(raw))


def _lzma_docx(path: Path, body: str) -> Path:
    """A `.docx` whose members are ZIP_LZMA (method 14). `zipfile` supports it
    and decompresses it through `lzma`, whose `LZMAError` derives from
    `Exception` directly -- so it is caught by nothing `_MEMBER_READ_ERRORS`
    listed before it."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_LZMA) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        archive.writestr("word/document.xml", f"<w:document {_W_NS}><w:body>{body}</w:body></w:document>")
    return path


def _rewrite_member(archive_path: Path, member: str, transform) -> None:
    """Rebuilds `archive_path` with `member` replaced -- the only way to write
    the parts a well-behaved OOXML writer refuses to produce."""
    with zipfile.ZipFile(archive_path) as source:
        entries = [(info.filename, source.read(info.filename)) for info in source.infolist()]
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as target:
        for name, data in entries:
            target.writestr(name, transform(data.decode("utf-8")) if name == member else data)


# -- the spreadsheet grid ------------------------------------------------------
#
# What turns a table into a sheet: sheet tabs, an A/B/C header row, the file's
# own row numbers down the left, and both of those frozen while the grid
# scrolls. The tests below pin the three things that can silently go wrong --
# a gutter that names the wrong cell, a grid that shears, and an attribute
# built out of the file -- plus the workbook-wide cell budget that made raising
# the per-sheet caps affordable.


def _fragment(preview_or_error, *, unavailable=None) -> str:
    """The `/preview` fragment, rendered through the REAL autoescaping
    environment rather than through a stand-in: every claim in these tests is
    about what Jinja actually emits."""
    return templating.env.get_template("office_preview.html").render(preview=preview_or_error, unavailable=unavailable)


class _Attributes(HTMLParser):
    """Every `(tag, attribute, value)` in a fragment, plus the text nodes."""

    def __init__(self) -> None:
        super().__init__()
        self.attributes: list[tuple[str, str, str | None]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            self.attributes.append((tag, name, value))

    def handle_data(self, data):
        self.text.append(data)


class _Slots(HTMLParser):
    """How many grid columns each `<tr>` of each `<table>` occupies.

    The HTML table anchoring algorithm, run over the rendered fragment: a cell
    claims the leftmost free slot, `colspan` claims that many across and
    `rowspan` reserves them in the rows below. This is the only way to catch a
    padding bug -- a ragged row LOOKS fine in the markup and shears in the
    browser.
    """

    def __init__(self) -> None:
        super().__init__()
        self.tables: list[list[int]] = []
        self._occupied: dict[int, set[int]] = {}
        self._row = -1
        self._widths: list[int] | None = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "table":
            self._widths = []
            self.tables.append(self._widths)
            self._occupied = {}
            self._row = -1
        elif tag == "tr" and self._widths is not None:
            self._row += 1
            self._occupied.setdefault(self._row, set())
            self._column = 0
        elif tag in ("td", "th") and self._widths is not None:
            across, down = int(values.get("colspan", 1)), int(values.get("rowspan", 1))
            while self._column in self._occupied[self._row]:
                self._column += 1
            for offset in range(across):
                for line in range(down):
                    self._occupied.setdefault(self._row + line, set()).add(self._column + offset)
            self._column += across

    def handle_endtag(self, tag):
        if tag == "tr" and self._widths is not None:
            taken = self._occupied[self._row]
            self._widths.append(max(taken) + 1 if taken else 0)


def test_the_gutter_carries_the_files_own_row_numbers_not_the_loop_index(tmp_path):
    """A worksheet's rows are sparse, so the Nth `<row>` element is not row N.
    The vault's own `2026-집행원장.xlsx` declares `<row r="1">` and then
    `<row r="3">`: 322 row elements ending at row 323.

    That is exactly the failure this feature could not afford. A row-number
    gutter exists so a reader can say "the wrong number is in D207" and find it
    again in Excel; numbering it `1..N` would name every row after the first
    gap one too low, and would be believed, because a number in a gutter looks
    like a fact rather than like a guess.
    """
    body = _rows(
        '<row r="1"><c r="A1" t="inlineStr"><is><t>one</t></is></c></row>',
        '<row r="3"><c r="A3" t="inlineStr"><is><t>three</t></is></c></row>',
        '<row r="4"><c r="A4" t="inlineStr"><is><t>four</t></is></c></row>',
    )
    source = _xlsx(tmp_path / "sparse.xlsx", [("S", body)])

    preview = office.preview(source)

    assert [row.number for row in preview.sheets[0].rows] == [1, 3, 4]
    assert '<th scope="row" class="office-rownum">3</th>' in _fragment(preview)
    assert '<th scope="row" class="office-rownum">2</th>' not in _fragment(preview), (
        "row 2 is a row the file does not have"
    )


def test_the_column_headers_come_from_a_fixed_alphabet_and_never_from_the_file():
    """The gutter's letters are a pure function of an index. Pinned as a unit
    because it is the reason the grid adds no new attack surface: there is no
    input to `column_label` a workbook can reach."""
    assert [office.column_label(index) for index in (0, 1, 25, 26, 27, 39, 51, 52)] == [
        "A",
        "B",
        "Z",
        "AA",
        "AB",
        "AN",
        "AZ",
        "BA",
    ]
    assert office.column_label(-1) == "", "total rather than raising on an index no caller passes"


def test_every_row_of_the_grid_occupies_exactly_the_sheets_width(tmp_path):
    """A grid whose rows are not all the same width shears: the browser slides
    the short row's cells left, under the wrong column letters, which is the
    same class of failure `_merge_map()`'s "a cell must never vanish under a
    span that is not visible" rule exists to stop.

    `Row.padding` is what keeps the right edge straight, and it cannot be
    `sheet.columns - sum(colspan)`: a `rowspan` reaching down from an earlier
    row occupies a column in this one WITHOUT putting a cell in it. The fixture
    has both -- a two-wide horizontal merge and a three-deep vertical one, plus
    a short row and a row that starts past column A.
    """
    body = (
        _rows(
            '<row r="1"><c r="A1" t="inlineStr"><is><t>title</t></is></c></row>',
            '<row r="2"><c r="A2" t="inlineStr"><is><t>tall</t></is></c>'
            '<c r="B2" t="inlineStr"><is><t>b2</t></is></c>'
            '<c r="C2" t="inlineStr"><is><t>c2</t></is></c>'
            '<c r="D2" t="inlineStr"><is><t>d2</t></is></c></row>',
            '<row r="3"><c r="B3" t="inlineStr"><is><t>b3</t></is></c></row>',
            '<row r="4"><c r="B4" t="inlineStr"><is><t>wide</t></is></c>'
            '<c r="C4" t="inlineStr"><is><t>covered</t></is></c>'
            '<c r="D4" t="inlineStr"><is><t>d4</t></is></c></row>',
        )
        + '<mergeCells count="2"><mergeCell ref="A2:A4"/><mergeCell ref="B4:C4"/></mergeCells>'
    )
    source = _xlsx(tmp_path / "ragged.xlsx", [("S", body)])
    preview = office.preview(source)

    slots = _Slots()
    slots.feed(_fragment(preview))

    (table,) = slots.tables
    # +1 for the row-number column, which is a grid column like any other.
    assert table == [preview.sheets[0].columns + 1] * len(table), "every row, header included, is the same width"
    assert preview.sheets[0].columns == 4


@needs_vault
def test_every_row_of_every_real_vault_sheet_occupies_the_sheets_width():
    """The same property against the files a reader actually has, because the
    merge shapes an export produces are not the ones a fixture thinks of --
    `2026-집행원장.xlsx` opens with a whole-width title merge over a 38-column
    sheet and carries twelve three-wide month merges under it."""
    workbooks = sorted(_VAULT.glob("*.xlsx"))
    assert workbooks, "the vault's own samples are what this asserts against"

    for workbook in workbooks:
        preview = office.preview(workbook)
        slots = _Slots()
        slots.feed(_fragment(preview))
        for sheet, widths in zip(preview.sheets, slots.tables, strict=True):
            assert widths == [sheet.columns + 1] * len(widths), f"{workbook.name} / {sheet.name} is ragged"


def test_no_attribute_in_the_grid_is_built_from_the_file(tmp_path):
    """The security property, asserted rather than argued.

    Before the grid, the only markup built from file content was `colspan` and
    `rowspan`, both `int`. The grid adds a header row, a row-number gutter, a
    tab per sheet and a caption -- four new places file content could have
    reached an attribute, and the design deliberately puts all four in TEXT
    position instead. So the claim to hold is not "the new attributes are
    escaped", it is "there are no new attributes": every attribute value in
    the fragment matches a closed allowlist, and the ONLY thing this hostile
    workbook can put anywhere is text.

    That is what makes a fill colour a genuinely different question. `style=`
    is the attribute a colour would need, escaping does not neutralise CSS
    inside one, and this test fails the moment one appears.
    """
    hostile = 'x" onmouseover="alert(1)" style="background:url(https://evil.example/b.png)'
    body = _rows(
        f'<row r="1"><c r="A1" t="inlineStr"><is><t>{hostile}</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>&lt;script&gt;alert(1)&lt;/script&gt;</t></is></c></row>'
    )
    source = _xlsx(tmp_path / "hostile.xlsx", [(f"{hostile}", body), ("expression(alert(1))", body)])

    fragment = _fragment(office.preview(source))

    parsed = _Attributes()
    parsed.feed(fragment)
    allowed = {
        ("class", None),
        ("role", frozenset({"radiogroup", "region"})),
        ("aria-label", frozenset({"Sheets", "Sheet grid"})),
        ("aria-live", frozenset({"polite"})),
        ("scope", frozenset({"col", "row"})),
        ("tabindex", frozenset({"0"})),
        ("type", frozenset({"radio"})),
        ("name", frozenset({"office-sheet"})),
        ("checked", frozenset({None, ""})),
        ("hidden", frozenset({None, ""})),
        ("colspan", None),
        ("rowspan", None),
        ("value", None),
    }
    integers = {"colspan", "rowspan", "value"}
    classes = {
        "office-preview",
        "office-workbook",
        "office-tabs",
        "office-tab",
        "office-panes",
        "office-pane",
        "office-sheet-name",
        "office-grid-scroll",
        "office-grid",
        "office-corner",
        "office-rownum",
        "office-b",
        "office-n",
        "office-preview-notes",
        "sr-only",
        "empty-state",
    }
    for tag, name, value in parsed.attributes:
        match = [values for attribute, values in allowed if attribute == name]
        assert match, f"<{tag} {name}=...> is a new attribute in this fragment"
        if name in integers:
            assert (value or "").isdigit(), f"{name}={value!r} is not an integer"
        elif name == "class":
            assert set((value or "").split()) <= classes, f"class={value!r} is not a template literal"
        elif match[0] is not None:
            assert value in match[0], f"{name}={value!r} is outside its allowlist"

    assert not [name for _tag, name, _value in parsed.attributes if name in ("style", "onmouseover")]
    # `style="` with a REAL quote can only be an attribute: the same eight
    # characters inside a cell come out as `style=&#34;`, which is the whole
    # difference this test exists to keep visible.
    assert 'style="' not in fragment, "a style attribute is the one this feature must not grow"
    assert 'onmouseover="' not in fragment
    # The hostile sheet name and the hostile cell are both present -- as TEXT.
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in fragment
    assert "style=&#34;background:url(https://evil.example/b.png)" in fragment, (
        "the hostile string is shown to the reader, as text"
    )


def test_the_panes_ship_visible_and_named_so_a_broken_script_degrades_to_the_old_stack(tmp_path):
    """`office_preview.js` hides all but the checked sheet as it initialises,
    and the fragment must NOT ship `hidden` on a pane -- the same rule
    `sidebar_tree` follows by emitting `<details open>` and letting sidebar.js
    re-collapse.

    The failure this prevents is specific: with `hidden` in the markup, any
    exception in the grid script leaves a reader looking at one sheet of four
    and no way to reach the other three. Without it, the same exception leaves
    the vertical stack of every sheet -- which is what this feature replaced,
    not a broken page.

    The NAME is the second half, and it was missing: the `<h3>` was emitted
    only for a one-sheet workbook, so the degraded four-sheet state was four
    stacked grids with nothing naming any of them -- the tab `<span>` and an
    `sr-only` `<caption>` were the only copies, and neither is on screen once
    the script that reveals the tabs has failed. Strictly worse than the stack
    this replaced, which titled every sheet.

    The tab strip is the mirror image and is asserted the other way: it ships
    `hidden` because it is the one control here that does nothing without the
    script -- the radios check and restyle on click either way, so an unwired
    strip is a control that looks live and changes nothing.

    Asserted on the ATTRIBUTE, not on the substring. `"hidden" not in
    fragment` was a whole-fragment substring check: it failed on a workbook
    whose first sheet is honestly named "hidden costs" (verified), and it
    would have passed on an `aria-hidden` that is not the property this is
    about at all.
    """
    body = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>x</t></is></c></row>')
    source = _xlsx(tmp_path / "four.xlsx", [(f"S{index}", body) for index in range(4)])
    honest = _xlsx(tmp_path / "honest.xlsx", [("hidden costs", body), ("other", body)])

    fragment = _fragment(office.preview(source))
    parsed = _Attributes()
    parsed.feed(fragment)
    hidden_on = [tag for tag, name, _value in parsed.attributes if name == "hidden"]

    assert fragment.count('<section class="office-pane">') == 4
    assert hidden_on == ["div"], "the tab strip, and nothing else, ships hidden"
    assert fragment.count('class="office-tabs"') == 1
    assert [name for name in re.findall(r'<h3 class="office-sheet-name">([^<]*)</h3>', fragment)] == [
        "S0",
        "S1",
        "S2",
        "S3",
    ], "every pane names itself in the shipped markup"
    assert fragment.count('type="radio"') == 4

    # A legitimate sheet name containing the word, which is what the old
    # substring form of this assertion failed on.
    honest_parsed = _Attributes()
    honest_parsed.feed(_fragment(office.preview(honest)))
    assert "hidden costs" in "".join(honest_parsed.text)
    assert [tag for tag, name, _value in honest_parsed.attributes if name == "hidden"] == ["div"]


def test_a_word_table_is_not_given_a_spreadsheet_gutter(tmp_path):
    """`office_cells` is shared by the Word document's `table` block, and a
    Word table has no column letters, no sheet row numbers and no reason to
    clip its text to a uniform column width. The grid is a SECOND macro for
    that reason; this fails if someone later folds them back together."""
    body = (
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc>"
        "<w:tc><w:p><w:r><w:t>b</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    source = _docx(tmp_path / "table.docx", body)

    fragment = _fragment(office.preview(source))

    assert 'class="office-table"' in fragment
    assert "office-grid" not in fragment
    assert "office-rownum" not in fragment
    assert 'scope="col"' not in fragment


def test_a_sheet_of_exactly_the_row_cap_is_not_reported_as_truncated(tmp_path):
    """The row-side twin of `test_a_sheet_as_wide_as_the_cap_is_not_reported_as
    _truncated`, and the same off-by-one -- still live on this side until the
    grid landed. `len(rows) >= _MAX_ROWS` cannot tell a sheet of exactly
    `_MAX_ROWS` rows from a longer one, so a sheet every row of which was shown
    was told "only the first N rows are shown".

    Truncation is now the ARRIVAL of a row this reader refuses, which is a fact
    about the file rather than an inference from the output. Both directions,
    so the note cannot pass by never appearing.
    """
    cap = office._MAX_ROWS

    def sheet_of(count):
        return _rows(
            *(
                f'<row r="{number}"><c r="A{number}" t="inlineStr"><is><t>r{number}</t></is></c></row>'
                for number in range(1, count + 1)
            )
        )

    exact = _xlsx(tmp_path / "exact.xlsx", [("S", sheet_of(cap))])
    over = _xlsx(tmp_path / "over.xlsx", [("S", sheet_of(cap + 1))])

    exact_preview, over_preview = office.preview(exact), office.preview(over)

    assert len(exact_preview.sheets[0].rows) == cap
    assert exact_preview.sheets[0].truncated is False
    assert not [note for note in exact_preview.notes if "rows are shown" in note]
    assert len(over_preview.sheets[0].rows) == cap
    assert over_preview.sheets[0].truncated is True
    assert [note for note in over_preview.notes if "rows are shown" in note]


def test_a_truncation_note_names_the_sheet_it_is_about(tmp_path):
    """ "A sheet was longer than 200 rows" was already vague; with TABS it is
    unusable, because three of the four sheets are off screen and the reader
    cannot tell whether the grid in front of them is the incomplete one. The
    row count is not a constant any more either -- the shared cell budget means
    two sheets in the same workbook stop at different places."""
    long_sheet = _rows(
        *(
            f'<row r="{number}"><c r="A{number}" t="inlineStr"><is><t>r</t></is></c></row>'
            for number in range(1, office._MAX_ROWS + 2)
        )
    )
    short_sheet = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>x</t></is></c></row>')
    source = _xlsx(tmp_path / "named.xlsx", [("긴 시트", long_sheet), ("짧은 시트", short_sheet)])

    notes = office.preview(source).notes

    assert [note for note in notes if note.startswith("“긴 시트”")], notes
    assert not [note for note in notes if note.startswith("“짧은 시트”")]


# -- the invariant: what the fragment emits IS what the budget counted --------
#
# Four rounds of the same bug class have now landed in this module, each found
# by a different reader after the previous one was fixed: `_merge_map()`
# expanding the range a `<mergeCell>` DECLARES (17 billion iterations from
# 1,116 bytes); `int()` on a 4,300-digit heading style and on a non-ASCII
# digit (both escaped as 500s); `_column_index()` quadratic in a reference's
# letter count (18.5 s from 400,000 letters); and then a `<row r>` at
# unbounded precision plus a cell budget spent in cells READ while the macro
# emitted cells PADDED. The shape never changes: a quantity the file declares
# is trusted, or the budget's unit is not the output's unit.
#
# So this is one invariant with one enforcing test, rather than a fifth point
# fix:
#
#   THE GRID THE FRAGMENT EMITS IS THE GRID THE BUDGET COUNTED.
#
#   1. every `<tr>` of every grid occupies exactly `sheet.columns + 1` slots,
#      measured by running the HTML table anchoring algorithm over the REAL
#      fragment (`_Slots`) rather than by trusting the dataclasses;
#   2. `office.grid_cells(sheet)` is exactly the number of grid SLOTS the
#      fragment lays out, so the budget and the payload are the same quantity
#      (the `<td>` count is that or fewer -- one element covers a merge);
#   3. that quantity, workbook-wide, never exceeds `office._MAX_CELLS`;
#   4. every row number in the gutter is an address a spreadsheet could hold,
#      `1 <= n <= office._MAX_ROW_NUMBER`;
#   5. and the FRAGMENT ITSELF is bounded, in characters, because clauses
#      (1)-(4) are all shape assertions about the grid and the grid is not the
#      only quantity the file controls.
#
# Clause (2) says "slots", and it says it because that is what it asserts. It
# read "exactly the number of `<td>` that come out" for a round, which is false
# for any sheet with a merge -- `grid_cells()` is `rows x columns`, the grid's
# AREA, and a `colspan`/`rowspan` covers several slots with one element.
# `office.grid_cells()`' own docstring says the true relation ("this **or
# fewer**") and the `<td>` assertion below is an inequality for the same
# reason; the summary here was the only place that disagreed with both.
#
# Clause (5) is the grid's copy of clause (6) on the document half, and it
# landed for the same reason: `_MAX_CELLS` is 24,000 grid cells and `_MAX_TEXT`
# lets each of them carry 2,000 characters, so the product -- 48 MB -- was a
# quantity nothing counted. Measured: one 2,000-character shared string
# referenced by every cell rendered a 48,250,816-byte fragment with all four
# shape clauses green and `notes` reporting the workbook shown whole. The
# amplifier lives in `xl/sharedStrings.xml`, a different zip member from the
# sheets, so `_MEMBER_BYTE_LIMIT` never sees the product either.
#
# `_HOSTILE_SHEETS` is where a new shape goes. Each entry is a workbook body
# that broke, or could break, one of the five -- so the next reader who finds
# a sixth adds a row there instead of a sixth test.


def _ragged_sheet(rows: int) -> str:
    """One 40-column row, then `rows - 1` rows holding a single cell in column
    A. `len(cells)` is 1 for almost every row and the macro emits 40, which is
    the exact gap the budget used to be blind to."""
    return _rows(
        _wide_row(office._MAX_COLUMNS),
        *(
            f'<row r="{number}"><c r="A{number}" t="inlineStr"><is><t>r{number}</t></is></c></row>'
            for number in range(2, rows + 1)
        ),
    )


def _cells_of(*letters: str) -> str:
    return "".join(f'<c r="{letter}1" t="inlineStr"><is><t>{letter}1</t></is></c>' for letter in letters)


def _cells_of_row(number: int, *letters: str) -> str:
    return "".join(f'<c r="{letter}{number}" t="inlineStr"><is><t>{letter}{number}</t></is></c>' for letter in letters)


#: `(name, [(sheet name, body)])`. Every one of these was rendered against the
#: unfixed module and broke at least one clause of the invariant above.
_HOSTILE_SHEETS = {
    # 5,940 bytes -> 35,960 rendered cells against a 24,000-cell budget, and
    # 160,000 across four sheets, with `truncated` false on all of them.
    "ragged": [(f"S{index}", _ragged_sheet(1000)) for index in range(office._MAX_SHEETS)],
    # 4,000-digit `<row r>`: 31,502 bytes -> a 16,250,618-byte fragment.
    "unbounded row numbers": [
        (
            f"S{index}",
            _rows(*(f'<row r="{"9" * 4000}"><c t="inlineStr"><is><t>x</t></is></c></row>' for _ in range(1200))),
        )
        for index in range(office._MAX_SHEETS)
    ],
    # `r="0"` and `r="-5"` are not addresses; a bare `int()` rendered both.
    "row numbers no sheet has": [
        (
            "S",
            _rows(
                '<row r="0"><c r="A1" t="inlineStr"><is><t>a</t></is></c></row>',
                '<row r="-5"><c r="A1" t="inlineStr"><is><t>b</t></is></c></row>',
                f'<row r="{office._MAX_ROW_NUMBER + 1}"><c r="A1" t="inlineStr"><is><t>c</t></is></c></row>',
            ),
        )
    ],
    # Rows out of ascending order under an ordinary vertical merge: the span
    # was anchored on the row emitted BELOW the one it covers, so `A5` vanished
    # and `B5` rendered under column header A. Slot widths [3, 2, 3].
    "rows out of order": [
        (
            "S",
            _rows(
                '<row r="5"><c r="A5" t="inlineStr"><is><t>A5</t></is></c>'
                '<c r="B5" t="inlineStr"><is><t>B5</t></is></c></row>',
                '<row r="2"><c r="A2" t="inlineStr"><is><t>A2</t></is></c>'
                '<c r="B2" t="inlineStr"><is><t>B2</t></is></c></row>',
            )
            + '<mergeCells count="1"><mergeCell ref="A2:A5"/></mergeCells>',
        )
    ],
    # Overlapping horizontal merges: the second was swallowed by the first
    # span's own columns while its covered coordinates still counted as
    # occupied, so `E1` rendered under header C. Slot widths [7, 5].
    "overlapping merges": [
        (
            "S",
            _rows(f'<row r="1">{_cells_of(*"ABCDEF")}</row>')
            + '<mergeCells count="3"><mergeCell ref="A1:B1"/><mergeCell ref="B1:C1"/>'
            '<mergeCell ref="C1:D1"/></mergeCells>',
        )
    ],
    # Two `<row r="3">` elements under a vertical merge. Slot widths [3, 3, 4].
    "duplicate row numbers": [
        (
            "S",
            _rows(
                '<row r="3"><c r="A3" t="inlineStr"><is><t>a</t></is></c>'
                '<c r="B3" t="inlineStr"><is><t>b</t></is></c></row>',
                '<row r="3"><c r="A3" t="inlineStr"><is><t>c</t></is></c>'
                '<c r="B3" t="inlineStr"><is><t>d</t></is></c></row>',
            )
            + '<mergeCells count="1"><mergeCell ref="A3:A4"/></mergeCells>',
        )
    ],
    # The whole-sheet Merge & Center, which is what a reader gets by selecting
    # the corner box and clicking one button.
    "whole sheet merged": [
        (
            "S",
            _rows(f'<row r="1">{_cells_of(*"ABC")}</row>', '<row r="2"><c r="A2"><v>1</v></c></row>')
            + '<mergeCells count="1"><mergeCell ref="A1:XFD1048576"/></mergeCells>',
        )
    ],
    # A merge anchored on a row Excel wrote no element for.
    "merge with no anchor row": [
        (
            "S",
            _rows(
                f'<row r="1">{_cells_of(*"ABC")}</row>',
                '<row r="3"><c r="A3" t="inlineStr"><is><t>x</t></is></c>'
                '<c r="B3" t="inlineStr"><is><t>y</t></is></c>'
                '<c r="C3" t="inlineStr"><is><t>z</t></is></c></row>',
            )
            + '<mergeCells count="1"><mergeCell ref="A2:A4"/></mergeCells>',
        )
    ],
    # A `<c r>` that goes BACKWARDS inside a row -- the column twin of "rows
    # out of order", and it was undefended. `_read_row()` padded forward and
    # then appended unconditionally, so `A1` landed at the next free slot
    # instead of its own address and rendered under column header D.
    "columns out of order": [
        (
            "S",
            _rows(
                '<row r="1"><c r="C1" t="inlineStr"><is><t>C1</t></is></c>'
                '<c r="A1" t="inlineStr"><is><t>A1</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>B1</t></is></c></row>'
            ),
        )
    ],
    # A short span whose colspan reaches over a column a TALLER span is still
    # occupying. `_apply_merges()` ASSIGNED into `carry`, so `C1:C5`'s five
    # rows were overwritten by `A2:D3`'s two and column C freed early: row 4
    # emitted a `<td>` for a slot the browser still considers occupied, and
    # slot width [5, 5, 5, 6, 5] broke clause (1).
    "a short merge reaching over a tall one": [
        (
            "S",
            _rows(*(f'<row r="{number}">{_cells_of_row(number, *"ABCDE")}</row>' for number in range(1, 6)))
            + '<mergeCells count="2"><mergeCell ref="C1:C5"/><mergeCell ref="A2:D3"/></mergeCells>',
        )
    ],
    # One 2,000-character shared string, referenced by every cell of a full
    # grid. Every SHAPE clause is green -- the grid is exactly the grid the
    # budget counted -- and the fragment was 48.2 MB.
    "one long shared string in every cell": [
        (
            "S",
            _rows(
                *(
                    f'<row r="{number}">'
                    + "".join(
                        f'<c r="{_column_name(index)}{number}" t="s"><v>0</v></c>'
                        for index in range(office._MAX_COLUMNS)
                    )
                    + "</row>"
                    for number in range(1, office._MAX_CELLS // office._MAX_COLUMNS + 1)
                )
            ),
        )
    ],
    # An empty `<row/>` still costs a `<tr>` with a gutter cell.
    "empty rows": [
        (
            "S",
            _rows(
                f'<row r="1">{_cells_of(*"ABC")}</row>',
                '<row r="2"/>',
                '<row r="3"><c r="B3" t="inlineStr"><is><t>b3</t></is></c></row>',
            ),
        )
    ],
}


#: The shared-string tables the shapes above need. Keyed the same way, and a
#: separate dict rather than a third element in each tuple because exactly one
#: shape has one: the 48 MB amplifier is a `<c t="s">` pointing at a member the
#: sheet body cannot contain.
_HOSTILE_SHARED = {"one long shared string in every cell": ["W" * office._MAX_TEXT]}

#: What the whole grid fragment may weigh, in characters -- clause (5). Derived
#: from `office.py`'s own two bounds rather than picked: `_MAX_CELLS` slots of
#: markup (a `<td class="office-n">…</td>` and its gutter share is well under
#: 64 characters) plus `_MAX_GRID_TEXT` characters of text, doubled because
#: escaping can grow a character into `&quot;`. The worst shape below measures
#: **474,825 characters (0.47 MB)** against this 1.94 MB -- re-measured
#: 2026-08-27 by rendering every `_HOSTILE_SHEETS` entry through `_fragment()`,
#: because this line said 1.06 MB and nothing checked it; the version with no
#: text budget at all measured 48.25 MB, so the margin is wide and this is not
#: a performance assertion about this machine.
_GRID_COST_CEILING = 64 * office._MAX_CELLS + 2 * office._MAX_GRID_TEXT

#: The same ceiling for the DOCUMENT fragment, and it did not exist: clause (5)
#: is a statement the grid half could make and the document half could not, so
#: no clause of `test_the_document_the_fragment_emits_is_the_document_the_
#: budget_counted` measured the fragment's length at all. `_MAX_BLOCKS` (400)
#: x `_MAX_PARAGRAPH_TEXT` (20,000) is 8,000,000 source characters and the page
#: emits ESCAPED ones, so a 17,045-byte `.docx` of apostrophes answered a
#: 21,005,951-character fragment. `office._MAX_DOCUMENT_TEXT` is the budget
#: that closes it and this is the absolute ceiling over it.
#:
#: FIVE and not two on the text term, because markupsafe spells `'` as `&#39;`
#: -- the worst single character, and the one the measured attack used. 64
#: characters apiece for the block/cell/outline-row slots, the same slot cost
#: the grid's term assumes.
_DOCUMENT_COST_TEXT = office._MAX_DOCUMENT_TEXT + office._MAX_OUTLINE_ROWS * (office._MAX_OUTLINE_TEXT + 1)
_DOCUMENT_FRAGMENT_CEILING = (
    64 * (office._MAX_BLOCKS + office._MAX_TABLE_CELLS + office._MAX_OUTLINE_ROWS) + 5 * _DOCUMENT_COST_TEXT
)


def test_the_display_budgets_are_small_enough_to_be_budgets() -> None:
    """The budgets are pinned in ABSOLUTE bytes, not only against each other.

    `_GRID_COST_CEILING` above is derived from `_MAX_CELLS` and
    `_MAX_GRID_TEXT`, which is right for the invariant it serves -- "the grid
    the fragment emits is the grid the budget counted" is a statement about
    the RELATIONSHIP between the output and the budget, and a derived ceiling
    is how you say that.

    It is also why that invariant cannot notice a budget being loosened:
    raising `_MAX_GRID_TEXT` raises the ceiling with it. Verified in round 48
    by multiplying it by 10,000 -- the whole file stayed green, including
    every clause of the invariant. The finding that put `_MAX_GRID_TEXT`
    there was an ABSOLUTE size (a 48,907-byte attachment rendering a
    48,250,816-byte fragment), so an absolute ceiling is the half that was
    missing.

    **The document term is `_DOCUMENT_FRAGMENT_CEILING`, not `_MAX_BLOCKS` x
    `_MAX_TEXT`.** It was the latter for one round, and that is 400 x 2,000 =
    800,000 -- the RUN clip, not the paragraph one. What bounds a paragraph is
    `_MAX_PARAGRAPH_TEXT` (20,000), so the real ceiling was 8,000,000 source
    characters, ten times the term this guard used, and the escaping factor
    the grid half applies was not applied to the document half at all. The
    number this test names is the one the assertion computes, which is the
    other half of what went wrong: the docstring said "~1.94 MB" while the
    expression was 2.74 MB, so the headroom it advertised was not the headroom
    it had.

    The number is deliberately loose. This is not a performance budget; it is
    a tripwire that makes loosening a display budget a decision somebody
    writes down rather than a constant somebody edits. Today's worst case is
    **3.79 MB** (1.94 MB of grid, 1.85 MB of document), so 8 MB leaves room to
    tune the constants for real reasons and still reddens the suite for a
    change of the order that motivated them.
    """
    worst_case = _GRID_COST_CEILING + _DOCUMENT_FRAGMENT_CEILING
    assert worst_case < 8_000_000, (
        f"the display budgets now admit a {worst_case / 1e6:.1f} MB fragment from one attachment; "
        "that is a deployment decision (one worker, one process per WIKI_ROOT), not a constant edit"
    )


def _assert_grid_invariant(preview) -> str:
    """The five clauses above, against the REAL fragment. Returns it."""
    fragment = _fragment(preview)
    slots = _Slots()
    slots.feed(fragment)
    grids = [sheet for sheet in preview.sheets if sheet.rows]

    assert len(slots.tables) == len(grids), "one <table> per non-empty sheet"
    emitted = 0
    for sheet, widths in zip(grids, slots.tables, strict=True):
        # (1) +1 for the row-number gutter, which is a grid column like any
        # other. A row that is short slides left in the browser, under column
        # letters that no longer describe it.
        assert widths == [sheet.columns + 1] * len(widths), f"“{sheet.name}” is ragged: {widths}"
        # (2) the budget's unit IS the payload's unit.
        assert office.grid_cells(sheet) == sum(width - 1 for width in widths[1:]), (
            f"“{sheet.name}”: grid_cells() is not what the macro emitted"
        )
        # (4) an address a reader can take back to Excel and find.
        for row in sheet.rows:
            assert 1 <= row.number <= office._MAX_ROW_NUMBER, f"row {row.number} is not an address"
        emitted += office.grid_cells(sheet)

    # (2) again, straight off the fragment: at most one `<td>` per grid slot
    # (a `colspan`/`rowspan` covers several with one element), plus the one
    # `td.office-corner` each grid's header row carries.
    assert fragment.count("<td") <= emitted + len(grids)
    # (3) the workbook-wide budget, in that same unit.
    assert emitted <= office._MAX_CELLS, f"{emitted} cells is past the workbook budget"
    # (5) THE FRAGMENT ITSELF, in characters. Clauses (1)-(4) are all about the
    # GRID, and a grid of exactly `_MAX_CELLS` slots is 48 MB when each slot
    # carries `_MAX_TEXT` characters -- which is a product neither of those two
    # constants can see. `_MAX_GRID_TEXT` is the third budget, and this is the
    # clause that would have caught its absence.
    assert len(fragment) <= _GRID_COST_CEILING, f"{len(fragment)} characters of fragment"
    return fragment


@pytest.mark.parametrize("shape", sorted(_HOSTILE_SHEETS))
def test_the_grid_the_fragment_emits_is_the_grid_the_budget_counted(tmp_path, shape):
    """The one invariant, against every shape that has broken it.

    Each of these is a file a reader could be sent, not a theoretical one --
    "Merge & Center over the whole sheet" is one click in Excel, and the rest
    are what a generator writes when nobody is checking. `office.py`'s stated
    design constraint is hostile input, so a shape that shears the grid or
    outspends the budget is a bug here whether or not Excel would write it.
    """
    source = _xlsx(
        tmp_path / f"{shape.replace(' ', '-')}.xlsx",
        _HOSTILE_SHEETS[shape],
        shared=_HOSTILE_SHARED.get(shape),
    )

    _assert_grid_invariant(office.preview(source))


def test_rows_that_arrive_out_of_order_are_rendered_in_ascending_order(tmp_path):
    """A `rowspan` only ever reaches DOWNWARD, so everything that reasons about
    one -- `_merge_map()`'s `bisect` over the rendered row numbers, and
    `_apply_merges()`' carry -- is only meaningful over rows in ascending
    order. Excel does not write them any other way; a hostile file can.

    Against the declared-coverage version this SHEARED: `<row r="5">` before
    `<row r="2">` with an ordinary `A2:A5` merge put the span on the row
    emitted BELOW the one it covered, so `A5` vanished and `B5` rendered under
    column header **A** -- slot widths [3, 2, 3] for a two-column sheet
    (measured; the width invariant above is what caught it).

    The carry rewrite is robust to the order on its own -- every row still
    comes out the same width -- so what the sort is for now is FIDELITY, and
    that is what this asserts: the merge the file declared is the merge the
    reader sees, and the gutter counts upward the way a spreadsheet does. A
    `bisect` over an unsorted list also answers arbitrarily, which is the
    other half of why the sort is not optional.
    """
    source = _xlsx(tmp_path / "order.xlsx", _HOSTILE_SHEETS["rows out of order"])

    (sheet,) = office.preview(source).sheets

    assert [row.number for row in sheet.rows] == [2, 5], "a gutter that counts downward is not a gutter"
    assert [(cell.text, cell.rowspan) for cell in sheet.rows[0].cells] == [("A2", 2), ("B2", 1)]
    # `A5` is inside `A2:A5`, so it is under the span rather than beside it --
    # and `B5` is where the file put it, in column B.
    assert [cell.text for cell in sheet.rows[1].cells] == ["B5"]
    _assert_grid_invariant(office.preview(source))


def test_a_cell_reference_that_goes_backwards_still_lands_on_its_own_column(tmp_path):
    """The column twin of the row sort above, and it was the undefended half.

    `_read_row()` computed the real column off `<c r>` and then only ever
    padded FORWARD before appending: for `<c r="C1"/><c r="A1"/>` the append
    landed at `len(cells)`, so `A1`'s value rendered under column header **D**
    and everything after it shifted right -- under the fragment's own note,
    "Row numbers and column letters are the sheet's own addresses."

    Not a shape Excel writes and exactly a shape a hostile file can, which is
    the same argument `_HOSTILE_SHEETS['rows out of order']` already makes.
    """
    source = _xlsx(tmp_path / "backwards.xlsx", _HOSTILE_SHEETS["columns out of order"])

    (sheet,) = office.preview(source).sheets

    assert [cell.text for cell in sheet.rows[0].cells] == ["A1", "B1", "C1"]
    _assert_grid_invariant(office.preview(source))


def test_a_carried_rowspan_is_never_shortened_by_a_span_that_reaches_over_it(tmp_path):
    """`carry[column + offset] = rowspan` ASSIGNED, so a shorter span freed a
    column a taller one was still holding.

    A span's own anchor column can never be carried -- the loop skips those --
    but the columns its `colspan` reaches over can be: `C1:C5` then `A2:D3`
    reset `carry[2]` from 5 to 2. Column C then came free two rows early, row 4
    emitted a `<td>` for a slot the browser still considers occupied, and the
    row was laid out one column past the sheet's own width (slot widths
    [5, 5, 5, 6, 5] against a four-wide sheet). A carry only ever grows.
    """
    source = _xlsx(tmp_path / "carry.xlsx", _HOSTILE_SHEETS["a short merge reaching over a tall one"])

    (sheet,) = office.preview(source).sheets

    # Rows 4 and 5 are still under `C1:C5`, so neither of them emits a cell
    # for column C: four cells across a five-column sheet. (Row 2 is the
    # `A2:D3` span plus `E2`; row 3 is under both spans and holds only `E3`.)
    assert [len(row.cells) for row in sheet.rows] == [5, 2, 1, 4, 4]
    _assert_grid_invariant(office.preview(source))


def test_the_readout_reads_a_carry_the_same_way_the_server_wrote_it(tmp_path):
    r"""`buildIndex`'s copy of the bug above, which outlived the Python fix.

    The script keeps the same per-column countdown over the table the server
    already rendered, because `cell.cellIndex` is the index among a row's own
    cells and is wrong for every row under a merge. It had the same
    `carry[column + k] = down`, and here the consequence is not a sheared grid
    -- the grid is the server's and was right -- but a bar that NAMES THE
    WRONG CELL. Reproduced in Chromium on the fixture below (2026-08-27):
    clicking the cell whose text is `D4` put **C4** in the readout, `E4` read
    `D4`, and both again on row 5 -- four of the sheet's sixteen cells
    misnamed, under the fragment's own note that the row numbers and column
    letters are the sheet's own addresses. `C1:C5`'s carry was cut from 4 to 2
    by `A2:D3` reaching over it, so column C came free two rows early and
    every cell to its right on rows 4 and 5 was read one column to the left.

    Two halves, because a Python test can see the source and the fragment but
    not the browser. The first says no write to `carry` may LOWER it, as a
    property over every assignment rather than as one spelling -- `"= down"
    not in body` would be satisfied by deleting the line as well as by fixing
    it. The second says the fixture the Chromium measurement was taken on
    still emits the shape that exercises a carry at all: a `colspan` reaching
    over a column a TALLER `rowspan` is still holding. Without it this is a
    test about a spelling.
    """
    script = (_TEMPLATES / "js" / "office_preview.js").read_text(encoding="utf-8")
    body = re.sub(r"//[^\n]*", "", script)
    body = body[body.index("function buildIndex(") : body.index("function reference(")]

    writes = re.findall(r"carry\[[^\]]+\]\s*=\s*([^;]+);", body)

    assert writes, "buildIndex no longer keeps a carry; this guard is about the one it kept"
    for written in writes:
        assert written.startswith("Math.max("), f"a carry is assigned rather than raised: {written}"

    source = _xlsx(tmp_path / "carry.xlsx", _HOSTILE_SHEETS["a short merge reaching over a tall one"])

    (sheet,) = office.preview(source).sheets

    (tall,) = [cell for cell in sheet.rows[0].cells if cell.rowspan > 1]
    (wide,) = [cell for cell in sheet.rows[1].cells if cell.colspan > 1]
    assert tall.rowspan > wide.rowspan, "the merge below has to be the SHORTER one, or nothing is cut short"
    assert wide.colspan > 2, "the short merge has to reach past the tall one's column, or it never touches its carry"


def test_a_rowspan_is_clamped_again_after_the_budget_deletes_the_rows_it_counted(tmp_path):
    """The clamp ran over the full row list and the budget clip deleted rows 30
    lines later, so a surviving row kept a `rowspan` measured against rows that
    were then gone -- the bound applied after the value that depends on it,
    which is this module's own named bug class.

    The consequence is not the one `_apply_merges()`' docstring used to name:
    browsers clip a `rowspan` to its row group, so nothing stretches. What is
    lost is that the fragment stops describing the grid this function counted,
    which is the whole of the invariant below.
    """
    # The one shape that reaches the clip: a sheet whose MERGES make it wider
    # than the read loop's estimate. Every row holds ONE cell, so the read loop
    # charges `len(rows) * 1` and takes all 1,000 of them; row 1's 40-column
    # merge then makes the sheet 40 wide, and `_apply_merges()` clips it to
    # `24000 // 40` = 600 rows -- with a `rowspan` on row 590 that was measured
    # against rows 601-700, which are no longer in the table.
    last = office._MAX_ROWS
    body = _rows(
        *(
            f'<row r="{number}"><c r="A{number}" t="inlineStr"><is><t>r{number}</t></is></c></row>'
            for number in range(1, last + 1)
        )
    ) + (
        f'<mergeCells count="2"><mergeCell ref="A1:{_column_name(office._MAX_COLUMNS - 1)}1"/>'
        '<mergeCell ref="A590:A700"/></mergeCells>'
    )
    source = _xlsx(tmp_path / "clamped.xlsx", [("S", body)])

    (sheet,) = office.preview(source).sheets

    assert len(sheet.rows) < last, "this fixture is only meaningful where the budget clip bites"
    for position, row in enumerate(sheet.rows):
        for cell in row.cells:
            assert position + cell.rowspan <= len(sheet.rows), (
                f"row {row.number} spans {cell.rowspan} rows out of {len(sheet.rows) - position} that are left"
            )
    _assert_grid_invariant(office.preview(source))


def test_an_elapsed_duration_is_not_wrapped_onto_a_clock(tmp_path):
    """`numFmtId` 45/46/47 and a bracketed `[h]` are ECMA-376's ELAPSED
    formats, and they were lumped in with the four clock formats.

    `strftime("%H:%M:%S")` throws the integer day part away, so 1.25 -- thirty
    hours -- rendered as `06:00:00` where Excel shows `30:00:00`. That is not a
    rougher version of the same number, it is a different one, which is the
    distinction `_format_kinds()` uses to justify converting anything at all.
    Custom codes hit the same path from the other side: `_FORMAT_LITERAL_RE`
    strips `[...]` sections before the h/s test, so `[h]:mm:ss` written as a
    `formatCode` also resolved to a clock time.
    """
    styles = (
        f"<styleSheet {_SHEET_NS}>"
        '<fonts count="1"><font/></fonts>'
        '<numFmts count="1"><numFmt numFmtId="166" formatCode="[h]:mm:ss"/></numFmts>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0"/></cellStyleXfs>'
        '<cellXfs count="3">'
        '<xf numFmtId="46" fontId="0"/>'
        '<xf numFmtId="166" fontId="0"/>'
        '<xf numFmtId="18" fontId="0"/>'
        "</cellXfs></styleSheet>"
    )
    body = _rows(
        '<row r="1"><c r="A1" s="0"><v>1.25</v></c><c r="B1" s="1"><v>1.25</v></c><c r="C1" s="2"><v>1.25</v></c></row>'
    )
    source = _xlsx(tmp_path / "elapsed.xlsx", [("S", body)], styles=styles)

    (row,) = office.preview(source).sheets[0].rows

    # The built-in and the custom code are the same family; the third cell is
    # a real clock format and stays one.
    assert [cell.text for cell in row.cells] == ["30:00:00", "30:00:00", "06:00:00"]


#: One case per EDGE of the number-format classifier that no other test could
#: tell right from wrong. Each of the four mutations below left the full suite
#: green while putting what `_format_kinds()`' own docstring calls "a different
#: fact" in a cell: `_DATE_FORMAT_IDS`' two ranges shortened by one, 45 dropped
#: from `_ELAPSED_FORMAT_IDS`, `_FORMAT_LITERAL_RE` losing its `[...]`
#: alternative, and `_ELAPSED_CODE_RE` losing `re.IGNORECASE`.
#:
#: `(numFmts, cellXfs entry, cell value, what Excel shows)`.
_FORMAT_EDGES = {
    # The last id of each CJK range. `range(27, 37)` / `range(50, 59)` are
    # written as half-open ranges, so their last members are the two ids an
    # off-by-one tidy-up drops -- and this wiki's content is substantially
    # Korean, which is what those calendars are for.
    "the last id of the first CJK date range": ("", '<xf numFmtId="36" fontId="0"/>', "46260", "2026-08-26"),
    "the last id of the second CJK date range": ("", '<xf numFmtId="58" fontId="0"/>', "46260", "2026-08-26"),
    # 45 (`mm:ss`) is in NEITHER `_TIME_FORMAT_IDS` nor `_DATE_FORMAT_IDS`, so
    # dropping it does not fall back to a clock time -- it falls all the way
    # back to the raw serial.
    "the elapsed built-in no other family holds": ("", '<xf numFmtId="45" fontId="0"/>', "1.25", "30:00:00"),
    # The case `_FORMAT_LITERAL_RE`'s own comment names: a currency format with
    # a bracketed section reads as a DATE, because `[Red]` contains a `d`.
    "a bracketed colour section in a currency format": (
        '<numFmts count="1"><numFmt numFmtId="166" formatCode="[Red]#,##0"/></numFmts>',
        '<xf numFmtId="166" fontId="0"/>',
        "46260",
        "46260",
    ),
    # Excel accepts `[H]` as readily as `[h]`; without `re.IGNORECASE` this is
    # the precise wrong number `_ELAPSED_FORMAT_IDS`' comment records -- thirty
    # hours shown as six o'clock.
    "an elapsed code spelled in capitals": (
        '<numFmts count="1"><numFmt numFmtId="167" formatCode="[H]:mm:ss"/></numFmts>',
        '<xf numFmtId="167" fontId="0"/>',
        "1.25",
        "30:00:00",
    ),
}


@pytest.mark.parametrize("edge", sorted(_FORMAT_EDGES))
def test_every_edge_of_the_number_format_classifier_shows_what_excel_shows(tmp_path, edge):
    """`_format_kinds()` converts at all because "showing 46260 where Excel
    shows a date is a different fact" -- so every branch that decides WHICH
    fact a cell holds needs a case that can only pass one way.

    Four of them had none. The tables and their two regexes were each mutable
    in an obvious-looking direction with the whole suite green, and each
    mutation put a different number on screen: a CJK-calendar date as a bare
    serial, a `mm:ss` duration as `1.25`, a red currency amount as the date
    `2026-08-26`, and a thirty-hour span as six o'clock.
    """
    numfmts, cellxf, value, expected = _FORMAT_EDGES[edge]
    styles = (
        f"<styleSheet {_SHEET_NS}>"
        '<fonts count="1"><font/></fonts>'
        f"{numfmts}"
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0"/></cellStyleXfs>'
        f'<cellXfs count="1">{cellxf}</cellXfs>'
        "</styleSheet>"
    )
    body = _rows(f'<row r="1"><c r="A1" s="0"><v>{value}</v></c></row>')
    source = _xlsx(tmp_path / "formats.xlsx", [("S", body)], styles=styles)

    (row,) = office.preview(source).sheets[0].rows

    assert [cell.text for cell in row.cells] == [expected]


def test_a_row_number_is_an_address_this_sheet_could_have(tmp_path):
    """`<row r="...">` was the one quantity in this module read with a bare
    `int()`, and a bare `int()` is not a bound: it refuses only above CPython's
    4,300-digit int/str limit, which is not a number anyone here chose.

    Every CELL reference is already bounded by `_CELL_REF_RE`'s `[0-9]{1,7}` --
    `XFD1048576` is the last cell Excel has -- so this is the same refusal
    applied to the same quantity read off a different attribute.

    Measured against the unfixed module: 4 sheets x 1200 rows of
    `<row r="9"*4000>` zips to 31,502 bytes and rendered a **16,250,618-byte**
    fragment (346 ms of parse plus 608 ms of Jinja, RSS 63 -> 237 MB) -- 35x
    the worst case `_MAX_CELLS` exists to pin, from a file costing one cell of
    that budget per row. It fails rather than hangs, in about a second.
    """
    huge = _xlsx(tmp_path / "bigrow.xlsx", _HOSTILE_SHEETS["unbounded row numbers"])
    unreal = _xlsx(tmp_path / "unreal.xlsx", _HOSTILE_SHEETS["row numbers no sheet has"])

    fragment = _fragment(office.preview(huge))
    rows = office.preview(unreal).sheets[0].rows

    assert len(fragment) < 1_000_000, f"{len(fragment)} bytes out of a 31 KB attachment"
    # `r="0"`, `r="-5"` and one past the last row Excel has: none is an
    # address, so each falls back to "the next row along" exactly as a `<row>`
    # with no `r` at all does.
    assert [row.number for row in rows] == [1, 2, 3]
    assert '<th scope="row" class="office-rownum">1</th>' in _fragment(office.preview(unreal))


def test_the_cell_budget_is_charged_in_the_cells_the_fragment_emits(tmp_path):
    """`_MAX_CELLS` used to be spent in cells READ (`len(cells)` off a `<row>`)
    while `office_grid` emits `len(row.cells) + row.padding`. On a ragged sheet
    those are not the same number, and the gap is the sheet's whole width.

    Measured against the unfixed module: a 34,626-byte workbook of four sheets,
    each row 1 = 40 columns and rows 2..1000 = one cell in column A, rendered
    **160,000 grid cells in a 1,681,482-byte fragment** -- 6.6x the budget --
    with `truncated` and `capped` false on every sheet, so `notes` told the
    reader the workbook was shown whole. It was. It just cost 6.6x what the
    "the worst case is unchanged BY CONSTRUCTION" claim promised.

    A single sheet does it too (8,385 bytes -> 36,000 cells), which is the
    half that has nothing to do with the per-sheet reserve.
    """
    four = _xlsx(tmp_path / "ragged4.xlsx", _HOSTILE_SHEETS["ragged"])
    one = _xlsx(tmp_path / "ragged1.xlsx", [("S", _ragged_sheet(900))])

    four_preview, one_preview = office.preview(four), office.preview(one)

    assert sum(office.grid_cells(sheet) for sheet in four_preview.sheets) <= office._MAX_CELLS
    assert sum(office.grid_cells(sheet) for sheet in one_preview.sheets) <= office._MAX_CELLS
    # And it SAYS so: a preview that quietly stops at row 450 while telling the
    # reader nothing is the silent-failure shape `notes` exists to refuse.
    assert len([note for note in four_preview.notes if "rows are shown" in note]) == office._MAX_SHEETS
    assert [note for note in one_preview.notes if "rows are shown" in note]
    for sheet in four_preview.sheets:
        assert office.grid_cells(sheet) >= office._MIN_SHEET_CELLS, f"“{sheet.name}” is a tab that opens onto nothing"


def test_a_wall_of_merge_elements_costs_the_window_not_the_file(tmp_path):
    """`_merge_map()` bounds the WORK each merge costs; how many merge elements
    there are is a separate quantity, and it was the last one in this module
    taken on trust. Every `<mergeCell>` past the point where one could still be
    honoured was parsed and held for nothing.

    Measured: 140,000 `<mergeCell ref="A1:A2"/>` on a two-row sheet is a 9,205
    byte attachment and cost **341 ms and 53.9 MB** of traced Python heap, on
    the same unauthenticated GET as everything else here -- from a file smaller
    than this test module. Bounded by the window `_merge_map()` will spend
    (`rows x _MAX_COLUMNS`, and `mergeCells` follows `sheetData` so the row
    count is final), and by the same "stop feeding the parser" rule the row cap
    already uses, it costs 8 ms and 1.5 MB.

    Asserted as a heap ceiling rather than a stopwatch, so it fails rather than
    hangs and does not depend on this machine's speed. The two-row sheet still
    gets its merge, which is the half that must not regress.
    """
    merges = "".join('<mergeCell ref="A1:B1"/>' for _ in range(140_000))
    body = (
        _rows(
            f'<row r="1">{_cells_of("A", "B")}</row>',
            '<row r="2"><c r="A2" t="inlineStr"><is><t>A2</t></is></c>'
            '<c r="B2" t="inlineStr"><is><t>B2</t></is></c></row>',
        )
        + f'<mergeCells count="140000">{merges}</mergeCells>'
    )
    source = _xlsx(tmp_path / "merges.xlsx", [("S", body)])
    assert source.stat().st_size < 20_000, "the point is that this is a small file"

    tracemalloc.start()
    try:
        preview = office.preview(source)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 8_000_000, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"
    assert preview.sheets[0].rows[0].cells[0].colspan == 2, "the merge the sheet can afford is still applied"
    _assert_grid_invariant(preview)


def test_a_shared_string_index_is_checked_against_the_table_it_indexes(tmp_path):
    """`strings[int(raw)]` was guarded with `except (ValueError, IndexError)`,
    which is every way that lookup can fail in Python except the one a file
    chooses: `strings[-1]` is not an error, it is the LAST shared string.

    So `<c t="s"><v>-1</v></c>` showed a reader a value from the other end of
    the workbook in a cell that holds nothing (verified: it rendered
    "LAST-STRING"). Not a crash and not an injection -- a preview quietly
    displaying a value the cell does not contain, which is the exact thing
    `Preview.notes` exists so that a reader never has to suspect.
    """
    body = _rows(
        '<row r="1"><c r="A1" t="s"><v>-1</v></c><c r="B1" t="s"><v>0</v></c><c r="C1" t="s"><v>99</v></c></row>'
    )
    source = _xlsx(tmp_path / "negative.xlsx", [("S", body)], shared=["first", "LAST-STRING"])

    (row,) = office.preview(source).sheets[0].rows

    assert [cell.text for cell in row.cells] == ["", "first", ""]


def test_a_sheet_name_is_clipped_like_every_other_string_from_the_file(tmp_path):
    """Every string this module takes out of a file goes through `_clip()` --
    every cell, every shared string, every Word run. The sheet name did not,
    and the grid now emits it three times per sheet (the tab, the pane's
    heading, the `<caption>`) where the old macro emitted it once.

    Measured against the unfixed module: four 900,001-character names in a
    5,565-byte workbook rendered a **7,202,662-byte fragment**, none of it
    visible -- `.office-tab > span` clips at 14rem and `.sr-only` hides the
    caption outright. Not an injection (the names are text position and
    correctly escaped, which the attribute-allowlist test above pins); purely
    payload, and invisible payload at that.

    The fixture is 40,000 characters a name rather than that original 900,001
    because `xl/workbook.xml` is now read under `_INDEX_BYTE_LIMIT`, and 3.6 MB
    of sheet names is cut before the FIRST `<sheet>` element closes -- that
    file no longer previews at all, which pins nothing about clipping. 40,000
    is still twenty times `_MAX_TEXT`, which is the property under test.
    """
    body = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>x</t></is></c></row>')
    source = _xlsx(tmp_path / "names.xlsx", [("N" * 40_000, body) for _ in range(office._MAX_SHEETS)])

    preview = office.preview(source)

    assert all(len(sheet.name) <= office._MAX_TEXT + 1 for sheet in preview.sheets)
    assert len(_fragment(preview)) < 100_000, "a sheet name cannot be the largest thing in the fragment"


def test_a_word_table_cannot_declare_more_columns_than_the_grid_has(tmp_path):
    """`<w:gridSpan w:val="...">` is a count the FILE declares that goes
    straight into a `colspan` attribute -- the Word twin of `<row r>`, and it
    was read with the same bare `int()`. Measured: 300 nines put a 300-digit
    `colspan` in the fragment. An `int`, so not an injection, but not a column
    count either, and HTML clamps `colspan` to 1000 regardless."""
    body = (
        f'<w:tbl><w:tr><w:tc><w:tcPr><w:gridSpan w:val="{"9" * 300}"/></w:tcPr>'
        "<w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    )
    source = _docx(tmp_path / "span.docx", body)

    preview = office.preview(source)

    assert preview.blocks[0].rows[0][0].colspan == office._MAX_COLUMNS
    assert f'colspan="{office._MAX_COLUMNS}"' in _fragment(preview)


def test_the_workbook_cell_budget_holds_four_big_sheets_to_one_worst_case(tmp_path):
    """The per-sheet caps used to be the only limit, and they MULTIPLIED: four
    sheets at 200 x 30 is 24,000 cells, and this route costs per cell. Raising
    the per-sheet ceilings alone to 1000 x 50 took a four-big-sheet synthetic
    from 145-252 ms and a 467 KB fragment to 1,346 ms and 3.98 MB -- measured
    on this machine, on an unauthenticated GET, in the one process that serves
    every page of the wiki.

    So the ceilings were raised behind a workbook-wide budget pinned to what
    the old caps could already cost. The worst case is unchanged BY
    CONSTRUCTION, which is the only version of this claim that survives someone
    later raising `_MAX_ROWS` again.
    """
    wide_row = _wide_row(office._MAX_COLUMNS)
    body = _rows(
        *(
            wide_row.replace('r="1"', f'r="{number}"').replace('1"', f'{number}"')
            for number in range(1, office._MAX_ROWS + 1)
        )
    )
    source = _xlsx(tmp_path / "big.xlsx", [(f"S{index}", body) for index in range(office._MAX_SHEETS)])

    preview = office.preview(source)

    rendered = sum(office.grid_cells(sheet) for sheet in preview.sheets)
    # EXACTLY the budget, with no overshoot allowance. This used to permit one
    # row of it per sheet, because the budget was checked before a row was read
    # and never again; `_apply_merges()` now clips the rows to
    # `budget // columns` once the sheet's real width is known, so the ceiling
    # is the number itself. The clip cannot cost a row of overshoot either, as
    # long as `_MIN_SHEET_CELLS` buys at least one row of `_MAX_COLUMNS`.
    assert office._MIN_SHEET_CELLS >= office._MAX_COLUMNS, "the smallest budget must buy a whole row"
    assert rendered <= office._MAX_CELLS, f"{rendered} cells is past the workbook budget"
    assert rendered > office._MAX_CELLS // 2, "the budget should be spent, not left on the table"
    for sheet in preview.sheets:
        spent = office.grid_cells(sheet)
        assert spent >= office._MIN_SHEET_CELLS, f"“{sheet.name}” is a tab that opens onto nothing"
        assert sheet.truncated is True
    assert len([note for note in preview.notes if "rows are shown" in note]) == office._MAX_SHEETS


def test_a_cell_the_text_budget_cut_spends_the_budget_it_was_cut_against(tmp_path):
    """`_TextBudget.take()` decremented `left` only on the branch that FITS.

    Once the remainder was smaller than a cell's text, every remaining cell was
    handed that same remainder again, so the workbook emitted `cells x
    remainder` characters rather than `_MAX_GRID_TEXT`. The in-suite hostile
    shape hid it by dividing exactly (200,000 % 2,000 == 0); at a shared string
    of 1,961 characters the same 48,907-byte attachment rendered a
    **46,813,046-character** fragment, 24x `_GRID_COST_CEILING`, with a 378 MB
    allocation peak.
    """
    length = 1961
    assert office._MAX_GRID_TEXT % length, "this fixture only bites when the budget does not divide exactly"
    body = _rows(
        *(
            f'<row r="{number}">'
            + "".join(
                f'<c r="{_column_name(index)}{number}" t="s"><v>0</v></c>' for index in range(office._MAX_COLUMNS)
            )
            + "</row>"
            for number in range(1, office._MAX_CELLS // office._MAX_COLUMNS + 1)
        )
    )
    source = _xlsx(tmp_path / "ragged-budget.xlsx", [("S", body)], shared=["W" * length])

    fragment = _assert_grid_invariant(office.preview(source))

    shown = sum(len(cell.text) for sheet in office.preview(source).sheets for row in sheet.rows for cell in row.cells)
    # `+ _MAX_CELLS` is the ellipsis every cut cell carries -- one character
    # apiece, and the marker that keeps the truncation visible.
    assert shown <= office._MAX_GRID_TEXT + office._MAX_CELLS, f"{shown} characters of cell text"
    assert len(fragment) <= _GRID_COST_CEILING


def test_a_sheet_whose_merges_precede_its_rows_still_shows_its_rows(tmp_path):
    """`_collect_merge()`'s bound is `_merge_map()`'s window, and the window is
    `len(rows)` -- which is only final once `</sheetData>` has closed.

    "`mergeCells` follows `sheetData` in schema order" is an ORDER the FILE
    declares, and taking it on trust is this module's own recurring shape. With
    the merge list first, `rows` is empty, the bound is `1 x _MAX_COLUMNS`, and
    the read stopped before a single `<row>` was fed: measured, a 1,401-byte
    `.xlsx` rendered "This sheet is empty." with `truncated`, `capped` and
    `wide` all false, so `notes` reported the workbook complete.
    """
    rows = _rows(
        *(
            f'<row r="{number}"><c r="A{number}" t="inlineStr"><is><t>data{number}</t></is></c></row>'
            for number in range(1, 21)
        )
    )
    merges = '<mergeCells count="3000">' + '<mergeCell ref="A1:B1"/>' * 3000 + "</mergeCells>"
    source = _xlsx(tmp_path / "merges-first.xlsx", [("S", merges + rows)])

    preview = office.preview(source)

    (sheet,) = preview.sheets
    assert len(sheet.rows) == 20
    assert [cell.text for cell in sheet.rows[0].cells][:1] == ["data1"]
    assert "This sheet is empty." not in _fragment(preview)


def test_a_cell_outside_the_window_does_not_take_the_rest_of_its_row_with_it(tmp_path):
    """`_read_row()` returned on the first `<c r>` past `_MAX_COLUMNS`.

    A `<c r>` is an ADDRESS and may go backwards -- that is the property this
    function's own docstring enforces one column further in -- so `<c
    r="AO1"/><c r="A1"/><c r="B1"/>` rendered a `<tr>` with no cells at all,
    under the note "only the first 40 columns are shown", which is false about
    a value in column A.
    """
    outside = _column_name(office._MAX_COLUMNS)
    body = _rows(
        f'<row r="1"><c r="{outside}1" t="inlineStr"><is><t>far</t></is></c>'
        '<c r="A1" t="inlineStr"><is><t>A1</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>B1</t></is></c></row>'
    )

    preview = office.preview(_xlsx(tmp_path / "far-cell.xlsx", [("S", body)]))

    (sheet,) = preview.sheets
    assert [cell.text for cell in sheet.rows[0].cells] == ["A1", "B1"]
    assert sheet.wide
    assert f"“S”: only the first {office._MAX_COLUMNS} columns are shown." in preview.notes


def test_a_phonetic_hint_is_not_part_of_the_cells_value(tmp_path):
    """`<rPh>` is the reading Excel writes whenever text is entered through a
    CJK IME, and it legally carries its own `<t>`.

    A whole-subtree `iter()` cannot tell it from the value's, so 日本橋 rendered
    as 日本橋ニホンバシ -- the same nested-element-wearing-a-familiar-tag shape as
    `<w:sectPrChange>` on the document half. Both the shared-string and the
    `inlineStr` path go through `_si_text()`.
    """
    body = _rows(
        '<row r="1"><c r="A1" t="s"><v>0</v></c>'
        '<c r="B1" t="inlineStr"><is><t>東京</t><rPh sb="0" eb="2"><t>トウキョウ</t></rPh></is></c></row>'
    )
    shared_part = (
        f'<sst {_SHEET_NS}><si><t>日본橋</t><rPh sb="0" eb="3"><t>ニホンバシ</t></rPh>'
        '<phoneticPr fontId="1"/></si></sst>'
    )
    source = _xlsx(tmp_path / "furigana.xlsx", [("S", body)], extra={"xl/sharedStrings.xml": shared_part})

    (sheet,) = office.preview(source).sheets

    assert [cell.text for cell in sheet.rows[0].cells] == ["日본橋", "東京"]


def test_a_numeric_cell_that_holds_no_number_is_clipped_like_every_other(tmp_path):
    """`_format_number()` hands `raw` back untouched when `float(raw)` raises,
    and that return was the one path out of `_read_cell()` with no `_clip()`.

    Measured: one `<c>` with no `t` whose `<v>` holds 500,000 junk characters
    reached the template at 200,001 characters -- 100x the `_MAX_TEXT` this
    module's comments call "one cell" -- with only the workbook text budget it
    would otherwise have swallowed whole standing under it.
    """
    body = _rows('<row r="1"><c r="A1"><v>' + "z" * 500_000 + "</v></c></row>")

    (sheet,) = office.preview(_xlsx(tmp_path / "junk-number.xlsx", [("S", body)])).sheets

    (cell,) = sheet.rows[0].cells
    assert len(cell.text) == office._MAX_TEXT + 1
    assert cell.numeric


def test_a_styles_part_a_preview_could_not_read_whole_says_so(tmp_path):
    """`_read_capped()` returns a truncation flag and `_read_spreadsheet()`
    threw it away.

    A cut before `</cellXfs>` leaves the workbook with NO number formats at
    all, so every date renders as its serial -- which `_format_kinds()`' own
    docstring calls "not an approximation at all -- it is a different fact" --
    while the unconditional note two lines down goes on saying dates are
    converted.
    """
    padding = "".join(f'<numFmt numFmtId="{200 + index % 100}" formatCode="0.00"/>' for index in range(20000))
    styles = (
        f"<styleSheet {_SHEET_NS}><numFmts>"
        + padding
        + "</numFmts>"
        + '<cellXfs count="2"><xf numFmtId="0"/><xf numFmtId="14"/></cellXfs></styleSheet>'
    )
    assert len(styles) > office._INDEX_BYTE_LIMIT
    body = _rows('<row r="1"><c r="A1" s="1"><v>46260</v></c></row>')

    preview = office.preview(_xlsx(tmp_path / "fat-styles.xlsx", [("S", body)], styles=styles))

    assert preview.sheets[0].rows[0].cells[0].text == "46260"
    assert (
        "This workbook stores more cell formats than a preview reads, so dates, times and percentages "
        "are shown as the numbers the file stores." in preview.notes
    )


def _shared_part_of_exactly(size: int) -> tuple[str, int, str]:
    """`(xl/sharedStrings.xml, how many <si>, the last one's text)`, `size` bytes.

    Built to land ON the limit rather than near it, because the off-by-one this
    guards is exactly there.
    """
    head, tail, wrapper = f"<sst {_SHEET_NS}>", "</sst>", "<si><t></t></si>"
    filler = "X" * 400
    entry = f"<si><t>{filler}</t></si>"
    count = (size - len(head) - len(tail)) // len(entry)
    body = entry * (count - 1)
    last = "X" * (size - len(head) - len(tail) - len(body) - len(wrapper))
    part = f"{head}{body}<si><t>{last}</t></si>{tail}"
    assert len(part.encode()) == size, len(part)
    return part, count, last


@pytest.mark.parametrize("over", [0, 1])
def test_a_shared_string_table_read_whole_is_not_reported_as_cut(tmp_path, over):
    """`_shared_strings()` broke on `consumed >= _INDEX_BYTE_LIMIT`.

    `consumed` is the sum of chunks already FED and drained, so a table whose
    decompressed size lands on exactly the limit -- or anywhere inside the 64
    KiB chunk that crosses it -- had every `<si>` collected and was still
    flagged, printing "This workbook stores more text than a preview reads, so
    some cells are shown empty" while no cell is empty. Every other cap in the
    module reports on `>`, and `>` alone is not enough at this read
    granularity: the crossing chunk is confirmed to have something after it.
    """
    part, count, last = _shared_part_of_exactly(office._INDEX_BYTE_LIMIT + over)
    body = _rows(f'<row r="1"><c r="A1" t="s"><v>{count - 1}</v></c></row>')

    preview = office.preview(_xlsx(tmp_path / "brim-strings.xlsx", [("S", body)], extra={"xl/sharedStrings.xml": part}))

    assert preview.sheets[0].rows[0].cells[0].text == last
    assert "This workbook stores more text than a preview reads, so some cells are shown empty." not in preview.notes


def test_a_shared_string_table_the_reader_really_cut_says_so(tmp_path):
    """The other side of the same flag: a table genuinely past the limit leaves
    blank cells, and a column of blanks reads as data unless something says
    otherwise."""
    part, count, _last = _shared_part_of_exactly(office._INDEX_BYTE_LIMIT + 3 * _CHUNK)
    body = _rows(f'<row r="1"><c r="A1" t="s"><v>{count - 1}</v></c></row>')

    preview = office.preview(_xlsx(tmp_path / "cut-strings.xlsx", [("S", body)], extra={"xl/sharedStrings.xml": part}))

    assert preview.sheets[0].rows[0].cells[0].text == ""
    assert "This workbook stores more text than a preview reads, so some cells are shown empty." in preview.notes


def _workbook_with_index(path: Path, workbook: str, body: str) -> Path:
    """A one-sheet `.xlsx` whose `xl/workbook.xml` is written by the caller.

    Hand-built rather than `_xlsx(..., extra=...)`, which would leave TWO
    members of that name in the zip and let the reader pick.
    """
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr(
            "xl/_rels/workbook.xml.rels",
            f'<Relationships {_REL_NS}><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        archive.writestr("xl/worksheets/sheet1.xml", f"<worksheet {_SHEET_NS}>{body}</worksheet>")
    return path


#: An index part built out of elements no reader here is looking for. Three
#: shapes, because they cost differently: flat siblings, siblings carrying an
#: attribute, and an opening CHAIN -- which drains nothing at all until its
#: innermost element closes, so a cap counted on drained elements cannot see
#: it. 512 KiB is `office._INDEX_BYTE_LIMIT`, i.e. each of these is a part
#: `_read_capped()` accepts whole.
_INDEX_JUNK = {
    "flat elements": "<a/>" * 131_072,
    "elements with an attribute": '<a b="1"/>' * 52_000,
    "an opening chain": "<a>" * 85_000 + "</a>" * 85_000,
}


def _workbook_with_rels(path: Path, rels: str, body: str) -> Path:
    """A one-sheet `.xlsx` whose `xl/_rels/workbook.xml.rels` is the caller's."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        archive.writestr(
            "xl/workbook.xml",
            f'{_WORKBOOK_HEAD}<sheet {_R_NS} name="S" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        archive.writestr("xl/_rels/workbook.xml.rels", rels)
        archive.writestr("xl/worksheets/sheet1.xml", f"<worksheet {_SHEET_NS}>{body}</worksheet>")
    return path


@pytest.mark.parametrize("junk", sorted(_INDEX_JUNK))
@pytest.mark.parametrize("part", ["xl/styles.xml", "xl/workbook.xml", "xl/_rels/workbook.xml.rels"])
def test_a_workbook_index_part_is_bounded_by_elements_and_not_only_by_bytes(tmp_path, part, junk):
    """Round 50 bounded the tree the two STREAMING walkers build
    (`_MAX_LIVE_ELEMENTS`, `_MAX_DOCUMENT_ELEMENTS`). The three parts that do
    not stream kept their old argument: `_INDEX_BYTE_LIMIT`'s comment said
    "bytes ARE the right unit here, unlike on the sheet side", which is the
    claim round 50 refuted one paragraph above it.

    Measured at 512 KiB -- a part `_read_capped()` accepts whole -- out of an
    attachment under 2.2 KB: 21,350,460 bytes of traced heap for the flat
    shape, 22,025,006 with an attribute apiece and **28,446,007** for an
    opening chain, all three answering one correct cell with `notes` reporting
    the workbook shown whole. That is 2.4x `_SHEET_COST_CEILING`, the absolute
    ceiling round 50 added for this half, and no `_HOSTILE_SHEETS` entry had
    this shape because every one of them is a WORKSHEET.

    Three assertions, because the fix has three ways to be wrong: the one real
    cell must still be read, the cost must be under the ceiling, and the cut
    must be SAID -- an index part stopped early loses sheets or number formats,
    which is the whole reason `_INDEX_BYTE_LIMIT`'s own note policy exists.
    """
    body = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>CELL</t></is></c></row>')
    payload = _INDEX_JUNK[junk]
    if part == "xl/styles.xml":
        source = _xlsx(
            tmp_path / "junk-index.xlsx", [("S", body)], styles=f"<styleSheet {_SHEET_NS}>{payload}</styleSheet>"
        )
        sentence = "This workbook stores more cell formats than a preview reads"
    elif part == "xl/workbook.xml":
        workbook = f'{_WORKBOOK_HEAD}<sheet {_R_NS} name="S" sheetId="1" r:id="rId1"/></sheets>{payload}</workbook>'
        source = _workbook_with_index(tmp_path / "junk-index.xlsx", workbook, body)
        sentence = "This workbook's own sheet list is larger than a preview reads"
    else:
        rels = (
            f'<Relationships {_REL_NS}><Relationship Id="rId1" Target="worksheets/sheet1.xml"/>'
            f"{payload}</Relationships>"
        )
        source = _workbook_with_rels(tmp_path / "junk-index.xlsx", rels, body)
        sentence = "This workbook's own sheet list is larger than a preview reads"

    preview = None

    def read():
        nonlocal preview
        preview = office.preview(source)

    peak = _peak_bytes(read)

    assert [cell.text for row in preview.sheets[0].rows for cell in row.cells] == ["CELL"]
    assert peak <= _SHEET_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"
    assert [note for note in preview.notes if note.startswith(sentence)], preview.notes


#: The two relationship types this preview has no grid for, spelled the way
#: `xl/_rels/workbook.xml.rels` spells them.
_REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _workbook_of_kinds(path: Path, entries, body: str) -> Path:
    """`entries` is `[(sheet name, relationship type, state)]`, in tab order.

    Hand-built because `_xlsx()` writes relationships with no `Type` attribute
    at all -- which is itself the case that must keep working, since a
    relationship this table does not recognise has to read as a worksheet.
    """
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", _CONTENT_TYPES)
        sheets = "".join(
            f'<sheet {_R_NS} name="{name}" sheetId="{index}" r:id="rId{index}"'
            + (f' state="{state}"' if state else "")
            + "/>"
            for index, (name, _kind, state) in enumerate(entries, start=1)
        )
        archive.writestr("xl/workbook.xml", f"{_WORKBOOK_HEAD}{sheets}</sheets></workbook>")
        relationships = "".join(
            f'<Relationship Id="rId{index}"'
            + (f' Type="{kind}"' if kind else "")
            + f' Target="{"chartsheets" if kind.endswith("chartsheet") else "worksheets"}/sheet{index}.xml"/>'
            for index, (_name, kind, _state) in enumerate(entries, start=1)
        )
        archive.writestr("xl/_rels/workbook.xml.rels", f"<Relationships {_REL_NS}>{relationships}</Relationships>")
        for index, (_name, kind, _state) in enumerate(entries, start=1):
            if kind.endswith("chartsheet"):
                archive.writestr(f"xl/chartsheets/sheet{index}.xml", f"<chartsheet {_SHEET_NS}><sheetPr/></chartsheet>")
            else:
                archive.writestr(f"xl/worksheets/sheet{index}.xml", f"<worksheet {_SHEET_NS}>{body}</worksheet>")
    return path


def test_a_chart_sheet_is_not_a_tab_asserting_that_it_is_empty(tmp_path):
    """A chart sheet's part RESOLVES and holds no `<sheetData>` at all, so it
    became a tab whose grid said "This sheet is empty." about a sheet that
    holds a chart -- a false statement about the file, in the one feature whose
    module docstring says the gaps are "said out loud in `Preview.notes` rather
    than left for a reader to discover". `truncated`/`capped`/`wide` are all
    false for it, so nothing else hedged the claim.

    And it spent one of `_MAX_SHEETS`: with six entries and two of them chart
    sheets, two real worksheets were pushed off the end of "Showing the first
    4 of 6 sheets" to make room for tabs that assert their own emptiness.

    The count in the note is a count of elements this reader saw, never one the
    file declared -- and the number of sheets in "the first 4 of N" is now
    counted off worksheets only, which is what a reader is comparing against.
    """
    worksheet = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>v</t></is></c></row>')
    entries = [
        ("Q1", f"{_REL_TYPE}/worksheet", ""),
        ("Q1 Chart", f"{_REL_TYPE}/chartsheet", ""),
        ("Q2", f"{_REL_TYPE}/worksheet", ""),
        ("Q3", f"{_REL_TYPE}/worksheet", ""),
        ("Q4", f"{_REL_TYPE}/worksheet", ""),
        ("Q4 Chart", f"{_REL_TYPE}/chartsheet", ""),
    ]

    preview = office.preview(_workbook_of_kinds(tmp_path / "charts.xlsx", entries, worksheet))

    assert [sheet.name for sheet in preview.sheets] == ["Q1", "Q2", "Q3", "Q4"]
    assert "This workbook has 2 chart or dialog sheets, which a preview does not draw." in preview.notes
    assert not [note for note in preview.notes if "Showing the first" in note]
    assert "This sheet is empty" not in _fragment(preview)


def test_a_relationship_type_this_table_does_not_know_is_still_a_worksheet(tmp_path):
    """The failure direction is chosen: an unknown or absent `Type` reads as a
    worksheet, so the rule can show too much and never drop a real tab.

    `_xlsx()` itself writes no `Type` at all, which is why this is the case to
    pin rather than an edge -- and openpyxl-written workbooks are the ones the
    suite's fixtures are modelled on.
    """
    worksheet = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>v</t></is></c></row>')
    entries = [("No type", "", ""), ("Odd type", f"{_REL_TYPE}/somethingElse", "")]

    preview = office.preview(_workbook_of_kinds(tmp_path / "untyped.xlsx", entries, worksheet))

    assert [sheet.name for sheet in preview.sheets] == ["No type", "Odd type"]
    assert not [note for note in preview.notes if "chart or dialog" in note]


@pytest.mark.parametrize(
    ("shape", "state", "body"),
    [
        (
            "a hidden sheet",
            "hidden",
            _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>v</t></is></c></row>'),
        ),
        (
            "a veryHidden sheet",
            "veryHidden",
            _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>v</t></is></c></row>'),
        ),
        (
            "a hidden row",
            "",
            _rows(
                '<row r="1"><c r="A1" t="inlineStr"><is><t>a</t></is></c></row>',
                '<row r="2" hidden="1"><c r="A2" t="inlineStr"><is><t>b</t></is></c></row>',
            ),
        ),
        (
            "a hidden row spelled the other legal way",
            "",
            _rows('<row r="1" hidden="true"><c r="A1" t="inlineStr"><is><t>a</t></is></c></row>'),
        ),
        (
            "a hidden column",
            "",
            '<cols><col hidden="1" min="3" max="3"/></cols>'
            + _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>a</t></is></c></row>'),
        ),
    ],
    ids=["hidden sheet", "veryHidden sheet", "hidden row", "hidden row, other spelling", "hidden column"],
)
def test_what_the_file_hides_is_drawn_and_said_out_loud(tmp_path, shape, state, body):
    """Nothing here reads a visibility flag in order to ACT on it -- a hidden
    row is still the file's own content, and the Download button hands the
    whole file over anyway -- but the preview was showing a DIFFERENT document
    from the one Excel shows and saying nothing about it.

    `<row hidden="1">` is what an applied AutoFilter and a collapsed outline
    group both write, so a filtered sheet previewed as the unfiltered one; a
    `state="hidden"` sheet got an ordinary tab; and the note that comes closest
    ("a gap in the numbers is a row the file left empty") actively teaches a
    reader that consecutive numbering means nothing was left out.

    One sentence for all three axes, and the content is still on screen -- the
    assertion is both halves, because dropping the rows would be the same
    defect in the other direction.
    """
    entries = [("S", f"{_REL_TYPE}/worksheet", state)]

    preview = office.preview(_workbook_of_kinds(tmp_path / "hidden.xlsx", entries, body))

    assert "Rows, columns and sheets the file hides are shown here; Excel does not show them." in preview.notes, shape
    assert preview.sheets[0].rows, shape


def test_a_workbook_that_hides_nothing_says_nothing_about_hiding(tmp_path):
    """The other half of the note policy: a sentence that is always there is
    not a caveat, and every real workbook in the vault would carry it."""
    source = _xlsx(
        tmp_path / "plain.xlsx", [("S", _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>v</t></is></c></row>'))]
    )

    notes = office.preview(source).notes

    assert not [note for note in notes if "hides" in note], notes
    for vault in sorted(_VAULT.glob("*.xlsx")):
        assert not [note for note in office.preview(vault).notes if "hides" in note], vault.name


def test_a_workbook_index_a_preview_could_not_read_whole_says_so(tmp_path):
    """`_sheet_targets()` dropped BOTH its truncation flags on the floor.

    A cut in `xl/workbook.xml` (or in its `.rels`) loses whole SHEETS, and
    "Showing the first 4 of N sheets" is counted off the list this reader
    already shortened -- so nothing on screen could describe the cut, in the
    note list that is this feature's honesty mechanism.

    The TOTAL cut -- every readable `<sheet>` entry past the limit -- is the
    half that reached the reader as a false statement about the file for a
    round: the flag is never consulted on the `_no_content_error` path, so a
    workbook whose sheet list this reader could not get to was told "No sheets
    could be found in this file." The two messages are asserted apart here,
    since the whole point is that they are different facts.
    """
    padding = "".join(f'<definedName name="n{index}">Sheet1!$A$1</definedName>' for index in range(20000))
    workbook = (
        f"<workbook {_SHEET_NS}><definedNames>{padding}</definedNames>"
        f'<sheets><sheet {_R_NS} name="S" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    assert len(workbook) > office._INDEX_BYTE_LIMIT
    body = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>a</t></is></c></row>')

    with pytest.raises(office.OfficePreviewError) as raised:
        office.preview(_workbook_with_index(tmp_path / "fat-index.xlsx", workbook, body))

    assert str(raised.value) == (
        "This workbook's own sheet list is larger than a preview reads, so no sheets could be read."
    )
    # The claim about the FILE is reserved for a file that really has none.
    with pytest.raises(office.OfficePreviewError, match="No sheets could be found"):
        office.preview(
            _workbook_with_index(
                tmp_path / "no-sheets.xlsx",
                f"<workbook {_SHEET_NS}><sheets/></workbook>",
                body,
            )
        )

    # And with the `<sheets>` element inside the cut, the workbook still
    # previews -- and says the list it read may be short.
    workbook = (
        f"<workbook {_SHEET_NS}>"
        f'<sheets><sheet {_R_NS} name="S" sheetId="1" r:id="rId1"/></sheets>'
        f"<definedNames>{padding}</definedNames></workbook>"
    )

    preview = office.preview(_workbook_with_index(tmp_path / "fat-index-2.xlsx", workbook, body))

    assert preview.notes[0] == (
        "This workbook's own sheet list is larger than a preview reads, so sheets may be missing."
    )


#: The enumerated, ENFORCED copy of `office._NON_UTF8_SIGNATURES` -- one row
#: per byte signature expat auto-detects as an encoding that is not
#: ASCII-compatible, written out here rather than read out of the module.
#:
#: The coverage half of `test_the_encoding_refusal_names_every_row_it_can_still_decide`
#: used to be `for signature in office._NON_UTF8_SIGNATURES:`, i.e. it iterated
#: the very constant it was supposed to pin, so a DELETED row was simply not
#: tested: five of the nine could be removed with the full suite green
#: (`b"\x00\x00\xfe\xff"`, `b"\xfe\xff"`, `b"\x00\x00\x00<"`, `b"\x00<"`,
#: `b"Lo\xa7\x94"`). `b"\x00<"` is the one that costs something: without it a
#: BOM-less UTF-16BE `word/document.xml` opening straight into `<!DOCTYPE`
#: matches no signature, spells its DTD tokens in bytes `_DTD_TOKENS` cannot
#: see, and reaches expat with entity expansion live -- the end-to-end defeat
#: `office._NON_UTF8_SIGNATURES`' own comment records as having happened once
#: already, and which `test_a_bomless_utf16be_doctype_is_refused_by_the_signature_table`
#: below reproduces as a payload rather than as a prefix.
_ENCODING_SIGNATURES = (
    (b"\x00\x00\xfe\xff", "utf-32be-bom"),
    (b"\xff\xfe\x00\x00", "utf-32le-bom"),
    (b"\xfe\xff", "utf-16be-bom"),
    (b"\xff\xfe", "utf-16le-bom"),
    (b"\x00\x00\x00<", "utf-32be-bare"),
    (b"<\x00\x00\x00", "utf-32le-bare"),
    (b"\x00<", "utf-16be-bare"),
    (b"<\x00", "utf-16le-bare"),
    (b"\x4c\x6f\xa7\x94", "ebcdic"),
)


@pytest.mark.parametrize(("signature", "label"), _ENCODING_SIGNATURES, ids=[row[1] for row in _ENCODING_SIGNATURES])
def test_every_encoding_signature_this_suite_names_still_refuses(tmp_path, signature, label):
    """One case per row of `_ENCODING_SIGNATURES`, the test file's own copy, so
    that deleting a row from `office._NON_UTF8_SIGNATURES` turns this red
    instead of quietly shrinking the loop."""
    source = _docx(tmp_path / f"{label}.docx", "")
    _rewrite_member(source, "word/document.xml", lambda _data, prefix=signature: prefix + b"<w:document/>")

    with pytest.raises(office.OfficePreviewError, match="text encoding"):
        office.preview(source)


def test_a_bomless_utf16be_doctype_is_refused_by_the_signature_table(tmp_path):
    """The payload `b"\x00<"` is the only thing standing between and expat, and
    the reason the row above cannot be tidied away as "redundant with
    `b"<\x00"`".

    No BOM, no XML declaration, big-endian: the part opens on a NUL, so the
    ASCII `_DTD_TOKENS` scan is blind to the `<!DOCTYPE` that follows and expat
    auto-detects UTF-16 from the NUL+`<` pair alone. Measured with only that
    row removed: this file previews and `&hi;` comes back EXPANDED.
    """
    source = _docx(tmp_path / "utf16be.docx", _paragraph("&hi;"))
    _rewrite_member(
        source,
        "word/document.xml",
        lambda xml: ('<!DOCTYPE w:document [<!ENTITY hi "EXPANDED-ENTITY-VALUE">]>' + xml).encode("utf-16-be"),
    )

    with pytest.raises(office.OfficePreviewError) as error:
        office.preview(source)

    assert "text encoding" in str(error.value)


def test_the_encoding_refusal_names_every_row_it_can_still_decide(tmp_path):
    """`bytes.startswith(tuple)` matches on ANY member, so a row whose prefix
    another row already covers can never be the row that refuses.

    Two of `_NON_UTF8_SIGNATURES` are in that state -- `b"\xff\xfe\x00\x00"`
    under `b"\xff\xfe"`, and `b"<\x00\x00\x00"` under the `b"<\x00"` the table
    grew when the four-byte UTF-16 prefixes were shortened to two -- and the
    comment beside them claimed all four UTF-32 rows were load-bearing. The
    set is pinned here so the next change to the table has to come back to
    that paragraph.
    """
    subsumed = {
        signature
        for signature in office._NON_UTF8_SIGNATURES
        if signature.startswith(tuple(other for other in office._NON_UTF8_SIGNATURES if other != signature))
    }

    assert subsumed == {b"\xff\xfe\x00\x00", b"<\x00\x00\x00"}

    # And the table is exactly the one `_ENCODING_SIGNATURES` names, which is
    # what makes the per-row cases above a bound on the module rather than a
    # loop over whatever it happens to hold.
    assert office._NON_UTF8_SIGNATURES == tuple(signature for signature, _label in _ENCODING_SIGNATURES)


@needs_vault
def test_a_workbook_that_fits_the_budget_is_shown_whole(tmp_path):
    """The other half, and the reason the caps moved at all: the vault's own
    `2026-집행원장.xlsx` is 38 columns wide and 323 rows long, and was losing
    8 columns and 123 rows to caps that were never about safety. Under the
    shared budget it renders complete, and this is the test that fails if
    someone lowers `_MAX_COLUMNS` back to 30."""
    preview = office.preview(_LEDGER)

    assert [sheet.columns for sheet in preview.sheets][0] == 38
    ledger = [sheet for sheet in preview.sheets if len(sheet.rows) > 100][0]
    assert ledger.rows[-1].number == 323, "the last row the file has"
    assert not any(sheet.truncated or sheet.wide or sheet.capped for sheet in preview.sheets)
    assert not [note for note in preview.notes if "are shown" in note and "”" in note]


# -- the Word document: the page, the outline, and the one invariant -----------
#
# The spreadsheet half of this file guards ONE named invariant against a table
# of shapes (`test_the_grid_the_fragment_emits_is_the_grid_the_budget_counted`)
# rather than accumulating a point fix per bug. The document half now has the
# same shape and for the same reason: everything below is one property --
# *what the fragment emits is bounded by what this reader counted, every
# attribute in it is an integer this server minted, and producing it COSTS no
# more than what this reader counted* -- checked against every document shape
# that has broken some clause of it.
#
# That last clause is new, and it is the generalisation the eighth round of
# this module's one bug class forced. The class was written down twice as "a
# quantity the file declares is trusted, or the budget's unit is not the
# output's unit". `_outline()` was neither: its budget was in the right unit
# (characters of outline) and it read no number out of the file. It simply
# spent the budget AFTER paying the cost -- `" ".join("".join(run.text for run
# in block.runs).split())` materialises every run of a heading and only then
# keeps 80 characters. So the class is really three shapes, and only the third
# is invisible to an output-shaped assertion: **the bound is applied after the
# work it was supposed to prevent.** Clause (6) is what makes that shape
# structural rather than a ninth point fix -- it prices the projection and the
# whole read in ALLOCATED BYTES, which is the unit that shape shows up in, and
# it is a ceiling rather than a stopwatch so it fails rather than hangs and
# does not depend on this machine's speed (the same choice
# `test_a_merge_is_counted_not_built` already makes).


def _list_item(text: str, *, level: str | None = None, style: str = "ListParagraph") -> str:
    """A Word list paragraph. `level` goes into `<w:ilvl w:val>` VERBATIM, so a
    fixture can hand it a value no `ilvl` could hold."""
    numbering = "<w:numPr>" + (f'<w:ilvl w:val="{level}"/>' if level is not None else "") + "</w:numPr>"
    return f'<w:p><w:pPr><w:pStyle w:val="{style}"/>{numbering}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>'


#: Exactly `office._MAX_TEXT` characters, so a run of it survives `_clip()`
#: whole and the only thing left to bound is how MANY of them a paragraph has.
#: One repeated token, so the fixture zips to a few kilobytes -- the point is
#: the ratio between the attachment and what reading it costs, and `str.split()`
#: allocates a fresh object per word whether or not the words repeat.
_LONG_RUN = ("token " * 400)[: office._MAX_TEXT]

#: `(name, document body)`. Every one of these breaks a clause of the invariant
#: below against some plausible-looking version of this code.
_HOSTILE_DOCUMENTS = {
    # `ilvl` values that are not a nesting depth. 4,400 digits is what put a
    # 4,300-digit style through `int()` and out of the route as a 500 before
    # `_HEADING_STYLE_RE`; the rest are what a bare `int()` accepts happily.
    "ilvl values no list has": "".join(
        _list_item(f"i{index}", level=level)
        for index, level in enumerate(["999999999", "-5", "9" * 4400, "&lt;script&gt;", "8", "0", ""])
    ),
    # 380 items alternating between depth 0 and depth 8. Without the
    # descend-one rule this opens and closes eight wrappers per item.
    "list depth whiplash": "".join(_list_item(f"w{index}", level="0" if index % 2 else "8") for index in range(380)),
    # A list longer than the block cap. The cap counts PARAGRAPHS; folding the
    # run into one block before it is applied would make this one block and
    # stop the cap binding, with the notes still reporting the document whole.
    "a list longer than the block cap": "".join(_list_item(f"L{index}") for index in range(3000)),
    # A document that is nothing but TABLE text, which is where
    # `_MAX_DOCUMENT_TEXT` was spent twice for every character: a cell's
    # paragraph is charged when it closes and its block is then thrown away by
    # `_close_element()`'s `<w:tc>` arm, and `_table_cell()` charges the same
    # characters again. 480,000 source characters against a 200,000 budget --
    # charge them twice and this collapses; refund them twice and the budget
    # stops binding at all.
    "a table of nothing but text": (
        "<w:tbl>"
        + ("<w:tr>" + f"<w:tc><w:p><w:r><w:t>{_LONG_RUN}</w:t></w:r></w:p></w:tc>" * 4 + "</w:tr>") * 60
        + "</w:tbl>"
    ),
    # More headings than the outline can list, each longer than a row can show.
    "more headings than the outline holds": "".join(
        _paragraph(f"{index} " + "제목" * 140, style="Heading2") for index in range(400)
    ),
    # Every style branch at once, plus a heading level past the six tags.
    "every paragraph style": (
        _paragraph("The title", style="Title")
        + _paragraph("The subtitle", style="Subtitle")
        + _paragraph("A pull quote", style="IntenseQuote")
        + _paragraph("h1", style="Heading1")
        + _paragraph("h9", style="Heading9")
        + _list_item("bullet")
        + _list_item("numbered", style="ListNumber")
        + "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>cell</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
    ),
    # A style name chosen to reach an attribute, and heading text chosen to
    # reach one too. Neither may appear anywhere but in text position.
    "styles and text that want to be attributes": (
        _paragraph('"&gt;&lt;img src=x onerror=alert(1)&gt;', style="Heading1")
        + _paragraph("t", style="Title&quot; onmouseover=&quot;alert(1)")
        + _list_item("x", level="1&quot; onload=&quot;alert(1)")
        + _paragraph("javascript:alert(1)", style="Heading2")
    ),
    # A single heading: no outline at all, which is a shape the outline's own
    # CSS column had to be taught about.
    "one heading only": _paragraph("Alone", style="Heading1") + _paragraph("body", style=""),
    # ONE heading, 1,900 runs, 2,000 characters each -- the input-side cost of
    # an output-side bound. `_MAX_TEXT` clips each RUN; nothing bounds the
    # NUMBER of runs in a paragraph but `_MEMBER_BYTE_LIMIT`, and 4 MiB of
    # `<w:r><w:t>` is one heading of ~3.8M characters. Every fixture above has
    # single-run headings, so none of them can see this: the ROW it produces
    # is 81 characters either way, and only clause (6) tells the two apart.
    "one heading made of thousands of runs": (
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        + f"<w:r><w:t>{_LONG_RUN}</w:t></w:r>" * 1900
        + "</w:p>"
        + _paragraph("second", style="Heading1")
    ),
    # Headings whose text is only whitespace, in the four shapes a real file
    # writes one: a space, a non-breaking space (`str.split()` treats it as
    # whitespace), a tab, a soft break. Each used to survive as a block and
    # produce an outline row that is an `<a href="#office-hN">` with NO
    # accessible name, inside a `navigation` landmark -- and each counted
    # toward the two-heading threshold, so a document could get a pane made
    # entirely of unnamed links.
    "headings that are only whitespace": (
        _paragraph(" ", style="Heading1")
        + _paragraph("\u00a0", style="Heading2")
        + '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:tab/></w:r></w:p>'
        + '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:br/></w:r></w:p>'
        + _paragraph("Real", style="Heading1")
        + _paragraph("Also real", style="Heading2")
    ),
    # Page breaks, in the three places one lands: between two runs (which is
    # how Word writes Ctrl+Enter), inside one run, and alone in a paragraph of
    # its own. Dropping the break glued `before`/`after` into one word that is
    # in no document; keeping it unconditionally left a phantom blank
    # paragraph spending one of `_MAX_BLOCKS`.
    "page breaks in every position": (
        _paragraph("1. 개요", style="Heading1")
        + '<w:p><w:r><w:t>before</w:t></w:r><w:r><w:br w:type="page"/></w:r><w:r><w:t>after</w:t></w:r></w:p>'
        + '<w:p><w:r><w:t>left</w:t><w:br w:type="page"/><w:t>right</w:t></w:r></w:p>'
        + '<w:p><w:r><w:br w:type="page"/></w:r></w:p>'
        + '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        + '<w:r><w:br w:type="page"/><w:t>2. 부문별 실적</w:t></w:r></w:p>'
    ),
    # One table cell holding one paragraph of a thousand runs. A cell shows
    # `_MAX_TEXT` characters and `_clip()` is a bound on the RESULT, so the
    # `"\n".join(...)` in front of it built every character the file put in
    # the cell first -- the same shape as the heading above, and older.
    "a table cell made of thousands of runs": (
        "<w:tbl><w:tr><w:tc><w:p>"
        + f"<w:r><w:t>{_LONG_RUN}</w:t></w:r>" * 1900
        + "</w:p></w:tc></w:tr></w:tbl>"
        + _paragraph("after the table")
    ),
    # A table whose ROWS are capped and whose CELLS were not. The emitted grid
    # is `rows x cells-in-row` and only the rows half was ever counted:
    # `_MAX_TABLE_ROWS` bounds one, `<w:gridSpan>` is clamped for one cell, and
    # `for cell in row:` had no ceiling at all -- 100 rows of 4,000 empty
    # `<w:tc/>` is 400,000 `<td>` out of a 4,863-byte attachment, with `notes`
    # reporting the document shown whole. An EMPTY cell is the point: it has no
    # text, so `_MAX_TEXT`, `_MAX_PARAGRAPH_TEXT` and `_MAX_BLOCKS` are all
    # blind to it, and every other fixture here holds at most one `<w:tc>`.
    #
    # **4,000 a row, which is the size the code admits**, and it was written at
    # 400 for one round on the ground that pricing the READ is "a different bug
    # from this one, and one that would mask it". It is not a different bug and
    # it does not mask anything: clause (6) is the read's own clause, and the
    # shrink is what kept it green -- at 4,000 the same fixture peaks at
    # **32,956,408 bytes** with `office._trim_row()` disabled, 5.2x
    # `_DOCUMENT_COST_CEILING`, from 2,801,506 bytes of `word/document.xml`.
    # That function is the fix (the cells past `_MAX_COLUMNS` are freed as each
    # row closes) and the peak is now 5,364,098.
    "a table with more cells in a row than the grid has": (
        "<w:tbl>" + ("<w:tr>" + "<w:tc/>" * 4000 + "</w:tr>") * office._MAX_TABLE_ROWS + "</w:tbl>"
    ),
    # MANY tables at the per-table cap. A table is ONE block and `_MAX_BLOCKS`
    # is 400, so the document-wide grid is `blocks x rows x cells-in-row` and
    # nothing counted the product: 125 of these is an 18,703-byte attachment
    # that rendered 500,000 `<td>` in a 4,621,938-byte fragment and 104 MB of
    # heap, with `notes` reporting the document shown whole and every clause of
    # this invariant green -- because every fixture beside it held exactly ONE
    # `<w:tbl>`, so the table could not express `N` of them.
    "many tables, each at the per-table cap": (
        "<w:tbl>" + ("<w:tr>" + "<w:tc/>" * office._MAX_COLUMNS + "</w:tr>") * office._MAX_TABLE_ROWS + "</w:tbl>"
    )
    * 125,
    # Tables nested one inside the next, which is the shape that took the block
    # cap off entirely: `_close_table()` holds its table in `pending` and the
    # OUTER table's `_drop_inside()` takes the inner one back out, so
    # `len(blocks) + len(pending)` oscillated 0 -> 1 and never reached
    # `_MAX_BLOCKS`. With the cap gone the per-close cost is quadratic in the
    # depth: 16,000 levels is a 2,122-byte attachment and was 78 s of one
    # unauthenticated GET.
    "tables nested one inside the next": (
        "<w:tbl><w:tr><w:tc>" * 600 + "<w:p><w:r><w:t>x</w:t></w:r></w:p>" + "</w:tc></w:tr></w:tbl>" * 600
    ),
    # A text box, in the two shapes Word writes one. Each `<w:txbxContent>`
    # holds a whole `<w:p>`, so `_document_blocks()` made a block of it AND
    # `_paragraph_runs()`' `iter()` collected the same runs into the paragraph
    # that contains it -- `before BOXTEXT after`, with the box's text also
    # standing alone above it. The `<mc:AlternateContent>` shape doubles that
    # again, since `<mc:Choice>` and `<mc:Fallback>` carry identical copies.
    "text boxes in a paragraph": (
        "<w:p><w:r><w:t>before </w:t></w:r><w:r><w:pict>"
        '<v:textbox xmlns:v="urn:schemas-microsoft-com:vml"><w:txbxContent>'
        "<w:p><w:r><w:t>PICTBOX</w:t></w:r></w:p></w:txbxContent></v:textbox></w:pict></w:r>"
        "<w:r><w:t> after</w:t></w:r></w:p>"
        + '<w:p><w:r><mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        "<mc:Choice><w:txbxContent><w:p><w:r><w:t>ALTBOX</w:t></w:r></w:p></w:txbxContent></mc:Choice>"
        "<mc:Fallback><w:txbxContent><w:p><w:r><w:t>ALTBOX</w:t></w:r></w:p></w:txbxContent></mc:Fallback>"
        "</mc:AlternateContent></w:r></w:p>"
    ),
    # A table inside a table cell. `_close_table()` filtered `pending` by
    # paragraph ownership only, so the INNER table's close reported the OUTER
    # cell's paragraphs as body paragraphs and hoisted them to the top level,
    # where `_table_block(outer)` read the same `<w:p>` children again -- and
    # the inner table rendered ABOVE the table it lives inside.
    "a table nested in a table cell": (
        "<w:tbl><w:tr><w:tc>"
        "<w:p><w:r><w:t>OUTERCELL</w:t></w:r></w:p>"
        "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>INNER</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
        "<w:p><w:r><w:t>AFTERINNER</w:t></w:r></w:p>"
        "</w:tc></w:tr></w:tbl>"
    ),
    # An ordinary table with TEXT in its cells, which no fixture above had:
    # every table here used empty `<w:tc/>`, and an empty cell holds no `<w:p>`
    # -- the one element `_document_blocks()` charges to `_MAX_BLOCKS`. So the
    # table cell paragraphs never reached `pending` and the table that dissolves
    # under the block cap could not be expressed. 51 x 8 is 408 cell paragraphs
    # in 1,738 bytes: it came out as 400 loose one-column paragraphs, no
    # `<table>` at all, and the paragraph AFTER the table was gone, under "This
    # document is longer than 400 paragraphs".
    "a table whose cells hold more paragraphs than the block cap": (
        _paragraph("INTRO")
        + "<w:tbl>"
        + ("<w:tr>" + "<w:tc><w:p><w:r><w:t>c</w:t></w:r></w:p></w:tc>" * 8 + "</w:tr>") * 51
        + "</w:tbl>"
        + _paragraph("AFTERWORD")
    ),
    # A `<w:sectPr>`-bearing paragraph produces NO block, so `_MAX_BLOCKS`
    # cannot see it, and `_Sections` holds every offer a container might still
    # take back. `office.py`'s own `_Sections` docstring records the cost
    # ("28,000 sections in a 16,642-byte attachment: 0.676 s and 39.7 MB") --
    # 6.3x what `_DOCUMENT_COST_CEILING` called the limit, in a file the
    # module describes and the suite had never rendered.
    "sections a preview never stops counting": _paragraph("the one paragraph this document has")
    + (
        "<w:p><w:pPr><w:sectPr>"
        '<w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/>'
        "</w:sectPr></w:pPr></w:p>"
    )
    * 28000,
    # RUNS. `_macros.html`'s `office_runs` emits `<strong><em>...</em></strong>`
    # per run and nothing counted runs: `_MAX_PARAGRAPH_TEXT` charges a run its
    # own `len(text)`, so 51 bytes of markup holding two apostrophes cost 2 of
    # the text budget and bought 35 characters of fragment. Measured, 9
    # paragraphs x 10,000 such runs is 16,062 bytes and answered 2,881,101
    # characters -- 1.56x `_DOCUMENT_FRAGMENT_CEILING` -- at 46.9 MB of heap,
    # with `notes` reporting the document shown whole.
    "paragraphs made of tens of thousands of runs": (
        "<w:p>" + "<w:r><w:rPr><w:b/><w:i/></w:rPr><w:t>&#39;&#39;</w:t></w:r>" * 10000 + "</w:p>"
    )
    * 9,
}

#: Every attribute the document fragment is allowed to emit, and what makes it
#: safe. The point of enumerating them is that the set is CLOSED: adding one
#: has to be argued here rather than noticed in review.
_DOCUMENT_ATTRIBUTE_SHAPES = {
    # A heading level, 1..6, as a class suffix -- a six-element set.
    ("class", re.compile(r"^office-h office-h[1-6]$")),
    ("class", re.compile(r"^office-lv[1-6]$")),
    # `Block.anchor`: an integer this server counted, bounded by `_MAX_BLOCKS`.
    ("id", re.compile(r"^office-h[0-9]{1,4}$")),
    ("href", re.compile(r"^#office-h[0-9]{1,4}$")),
    # Table spans, unchanged: `int`s from `office_cells`.
    ("colspan", re.compile(r"^[0-9]{1,3}$")),
    ("rowspan", re.compile(r"^[0-9]{1,3}$")),
    # THE PAPER, and the one shape this set grew by when `<w:sectPr>` started
    # being read. It is a CLASS LIST drawn from a closed set, not a number:
    # `office.py` bounds `w:pgSz`/`w:pgMar` and then quantizes them to one of
    # `office._PAPERS` and to a quarter-inch count 1..8, so the file's numbers
    # decide WHICH of `office.css`'s hand-written rules applies and never what
    # any of them says. The alternative -- `style="--page-w:816;..."` -- is a
    # genuinely different KIND of sink and is refused for that reason:
    # autoescape closes the HTML container completely and provides nothing at
    # all inside a CSS one, so `816;background:url(https://evil.example/x)`
    # would be emitted verbatim and fetched. The paper names are spelled out
    # here rather than imported so that adding one to `office.py` fails this
    # test until it is argued here too.
    (
        "class",
        re.compile(
            r"^office-page(?: office-pg-(?:letter|letter-land|legal|legal-land"
            r"|a4|a4-land|a5|a5-land|b5|b5-land)"
            r" office-pmv-[1-8] office-pmh-[1-8])?$"
        ),
    ),
}
#: Attribute values that are fixed literals in the macro, not derived from
#: anything: class names, the outline's label, `<details open>`.
_DOCUMENT_FIXED_ATTRIBUTES = {
    "class": {
        "office-preview office-doc",
        "office-outline",
        "office-outline-box",
        "office-outline-count",
        "office-outline-list",
        "office-desk",
        "office-title",
        "office-subtitle",
        "office-quote",
        "office-list",
        "office-li-num",
        "office-p",
        "office-scroll",
        "office-table",
        "office-preview-notes",
        "office-b",
        "office-n",
        "office-b office-n",
        # The note groups, and there are TWO pairs because the fragment can be
        # wrong about two different things. `office_notes` ships the
        # continuous-sheet row visible and the paged rows `hidden`, and
        # `office_preview.js` swaps them only once it has actually laid pages
        # out -- so the un-scripted state carries the note that is true of it.
        "office-note-flat",
        "office-note-paged",
        # The other pair is the file's own paper against the window's, and it
        # is swapped by a MEDIA QUERY rather than by script: below
        # `office.css`'s phone breakpoint `--page-squeeze` overrides the width
        # and both margins, so "The page size is the file's own" is false
        # there -- for a reader with a dead script exactly as much as for one
        # without, which is why no script may be involved in choosing.
        "office-note-paper",
        "office-note-squeezed",
    },
    "aria-label": {"Document outline"},
    "open": {None, "", "open"},
    "hidden": {None, "", "hidden"},
}


#: What the outline projection is allowed to allocate, derived from its own
#: bound rather than picked: the rows themselves are at most
#: `_MAX_OUTLINE_ROWS * (_MAX_OUTLINE_TEXT + 1)` characters, and 100x that is
#: room for the entry objects, the heading list and every transient in between.
#: The version that built the whole heading before clipping it peaked at
#: 54.0 MB here, so the margin is three orders of magnitude wide and this
#: ceiling is not a performance assertion about this machine.
_OUTLINE_COST_CEILING = 100 * office._MAX_OUTLINE_ROWS * (office._MAX_OUTLINE_TEXT + 1)

#: What reading a whole `.docx` is allowed to allocate. An ABSOLUTE number of
#: bytes, and it was `3 * office._MEMBER_BYTE_LIMIT // 2` -- 6,291,456, "1.5x
#: the only input bound this path has" -- for several rounds. Two things were
#: wrong with that, and only the second is about the arithmetic.
#:
#: The first is that it was not true. It is asserted over `_HOSTILE_DOCUMENTS`
#: alone, and `office.py`'s own prose described shapes that are not in that
#: table and blew straight through it: `_Sections`' docstring records "28,000
#: sections in a 16,642-byte attachment: 0.676 s and 39.7 MB of traced heap" --
#: 6.3x the number the same repository called the limit -- and the run-count
#: shape reached 46.9 MB. Both are in the table now, and what closed them is
#: `office._MAX_DOCUMENT_ELEMENTS`: bytes read and elements built are different
#: quantities, and nothing was bounding the second.
#:
#: The second is that a ceiling derived from `_MEMBER_BYTE_LIMIT` cannot see
#: `_MEMBER_BYTE_LIMIT` change, which is round 48's finding in the guard that
#: was supposed to answer it. So this is a literal, re-measured across every
#: entry below (2026-08-28, after the row/cell wrapper descent and the table
#: text refund): the worst is 7.53 MB (the sections shape) and the next is
#: 7.09 MB (100 rows x 4,000 `<w:tc/>`), so 8 MB is those with room and still
#: an order of magnitude under what any of them used to cost. This is also the
#: one place the 100 x 4,000 figure is written down -- `office._trim_row()`'s
#: docstring kept a second copy and it went 33% low without anything noticing.
_DOCUMENT_COST_CEILING = 8_000_000

#: The same for a whole `.xlsx`, and it did not exist: `_GRID_COST_CEILING`
#: above prices the FRAGMENT, so nothing on the spreadsheet half priced the
#: read at all -- which is how a worksheet holding no `<row>` reached 138 MB of
#: live `ElementTree` out of 9,109 bytes with every clause of the grid
#: invariant green. `office._MAX_LIVE_ELEMENTS` is the bound; this is the
#: absolute number over it. Re-measured 2026-08-28 after `_MAX_INDEX_ELEMENTS`
#: landed: that shape is 9.46 MB, the worst `_HOSTILE_SHEETS` entry is 6.71 MB,
#: the worst junk INDEX part (512 KiB of `<a b="1"/>` in `xl/styles.xml`, which
#: `test_a_workbook_index_part_is_bounded_by_elements_and_not_only_by_bytes`
#: prices against this same ceiling) is 8.96 MB, and the vault's largest
#: workbook is 2.75 MB.
_SHEET_COST_CEILING = 12_000_000


def _peak_bytes(work) -> int:
    """Bytes allocated at the high-water mark of `work()`, and its result."""
    tracemalloc.start()
    try:
        work()
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return peak


def _assert_document_invariant(preview) -> str:
    """The document invariant, against the REAL fragment. Returns it."""
    fragment = _fragment(preview)
    parsed = _Attributes()
    parsed.feed(fragment)

    # (1) Nothing the file wrote reaches an attribute. Every attribute value is
    # either a fixed literal or matches one of the integer-shaped patterns.
    for tag, name, value in parsed.attributes:
        if name in _DOCUMENT_FIXED_ATTRIBUTES and value in _DOCUMENT_FIXED_ATTRIBUTES[name]:
            continue
        assert any(key == name and pattern.fullmatch(value or "") for key, pattern in _DOCUMENT_ATTRIBUTE_SHAPES), (
            f"<{tag} {name}={value!r}> is not one of the shapes this fragment is allowed to emit"
        )

    # (2) The outline and the headings agree, exactly. One `id` per heading,
    # one row per listed heading, no dangling row and no duplicate id.
    ids = [value for _tag, name, value in parsed.attributes if name == "id"]
    hrefs = [value for _tag, name, value in parsed.attributes if name == "href"]
    assert len(ids) == len(set(ids)), f"duplicate heading id: {ids}"
    assert all(href[1:] in set(ids) for href in hrefs), "an outline row points at no heading in this fragment"
    assert len(hrefs) == len(preview.outline)
    # And every row NAMES the heading it points at. An outline row is an
    # anchor inside a `navigation` landmark, so a row whose text collapses to
    # nothing is a link with no accessible name -- which is what a heading
    # holding one space, one NBSP or one `<w:br>` used to produce. The rule
    # that makes this true is `office._trim_runs()`: such a paragraph is
    # Word's blank line and never becomes a block at all, so it is also not
    # counted toward the two-heading threshold.
    for entry in preview.outline:
        assert entry.text.strip(), "an outline row is an anchor with no accessible name"

    # (3) The outline is bounded in the unit the fragment emits -- characters,
    # not headings -- because it is a second copy of every heading's text.
    assert len(preview.outline) <= office._MAX_OUTLINE_ROWS
    for entry in preview.outline:
        assert len(entry.text) <= office._MAX_OUTLINE_TEXT + 1, entry.text
        assert 1 <= entry.level <= 6

    # (4) `_MAX_BLOCKS` counts paragraphs, and the FRAGMENT has to stay in that
    # unit. Grouping a run of list items into one block before the cap is
    # applied would make a 100,000-item list one block and stop the cap
    # binding, with `notes` still reporting the document shown whole.
    assert len(preview.blocks) <= office._MAX_BLOCKS
    # The page only -- `office_notes` emits `<li>`s of its own, and they are
    # this module's fixed sentences, not the file's items.
    page = fragment.split('<ul class="office-preview-notes"')[0]
    assert page.count("<li") <= office._MAX_BLOCKS, "more list items were emitted than blocks were counted"
    # (5) The descend-one rule: at most one `<ul>` wrapper per item, so a file
    # that alternates depth 0 and depth 8 cannot multiply the element count by
    # its own claimed depth.
    assert page.count('<ul class="office-list"') <= page.count("<li") + 1
    # (5b) A table's grid is bounded in BOTH directions. `office_cells` emits
    # one `<td>` per `Cell`, so the payload is `rows x cells-in-row` and
    # `_MAX_TABLE_ROWS` is only half of it -- the cells half had no ceiling at
    # all, and an empty `<w:tc/>` carries no text for any other cap to see.
    table_cells = 0
    for block in preview.blocks:
        if block.kind != "table":
            continue
        assert len(block.rows) <= office._MAX_TABLE_ROWS, f"{len(block.rows)} table rows"
        for row in block.rows:
            assert len(row) <= office._MAX_COLUMNS, f"{len(row)} cells in one table row"
        table_cells += sum(len(row) for row in block.rows)
    # (5c) AND ACROSS THE DOCUMENT, which is the half (5b) could not see: a
    # table is ONE block and `_MAX_BLOCKS` allows 400 of them, so the emitted
    # grid is `blocks x rows x cells-in-row` -- 125 tables at the per-table cap
    # is 500,000 `<td>` out of an 18,703-byte attachment, with every clause
    # above green. The identical "per sheet it multiplies by `_MAX_SHEETS`"
    # lesson the spreadsheet half records in `_MAX_CELLS`' own comment.
    assert table_cells <= office._MAX_TABLE_CELLS, f"{table_cells} table cells across the document"
    assert fragment.count("<td") <= table_cells, "more <td> were emitted than table cells were counted"

    # (6) THE COST IS BOUNDED IN THE SAME UNIT AS THE OUTPUT. Clauses (1)-(5)
    # are all assertions about the fragment, and the eighth round of this
    # module's bug class produced a byte-identical fragment: `_outline()`
    # emitted the same 81-character row whether it clipped before or after
    # building the whole heading. What separated them was 54.0 MB. So the
    # projection is priced too -- re-run over the blocks the preview kept,
    # which is the identical call with the identical result.
    assert _peak_bytes(lambda: office._outline(preview.blocks)) <= _OUTLINE_COST_CEILING, (
        "the outline cost more to produce than the outline is allowed to be"
    )

    # (7) THE FRAGMENT ITSELF, in characters -- the clause the grid has had
    # since round 48 and the document half did not. Clauses (1)-(6) are about
    # attributes, outline rows, block counts, table dimensions and the heap,
    # and a 17,045-byte `.docx` of 400 paragraphs of apostrophes cleared every
    # one of them while answering 21,005,951 characters, because
    # `_MAX_BLOCKS` x `_MAX_PARAGRAPH_TEXT` is 8,000,000 SOURCE characters and
    # the page emits escaped ones. `office._MAX_DOCUMENT_TEXT` is the budget.
    assert len(fragment) <= _DOCUMENT_FRAGMENT_CEILING, f"{len(fragment)} characters of fragment"
    return fragment


@pytest.mark.parametrize("shape", sorted(_HOSTILE_DOCUMENTS))
def test_the_document_the_fragment_emits_is_the_document_the_budget_counted(tmp_path, shape):
    source = _docx(tmp_path / f"{shape.replace(' ', '-')}.docx", _HOSTILE_DOCUMENTS[shape])

    preview = None

    def read():
        nonlocal preview
        preview = office.preview(source)

    # Clause (6), end to end: the whole read, not just the projection. Priced
    # here rather than inside `_assert_document_invariant` so it covers
    # `_document_blocks`/`_table_block` too and so the ceiling is checked
    # against a file on disk with a size to compare it to.
    peak = _peak_bytes(read)

    _assert_document_invariant(preview)
    assert peak <= _DOCUMENT_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"


@needs_vault
def test_every_real_vault_document_satisfies_the_document_invariant():
    """The synthetic shapes above are the hostile half; these are the files the
    reader actually has.

    Resolved from `__file__` and hard-failing on an empty corpus, which is what
    its two siblings (`test_every_row_of_every_real_vault_sheet_occupies_the_
    sheets_width`, `test_a_workbook_that_fits_the_budget_is_shown_whole`)
    already do. It used to read `Path("wiki_data/attachments")` -- relative to
    the process's working directory -- and `pytest.skip("no vault attachments
    in this checkout")` when the glob came back empty, so running the suite
    from anywhere but the repository root turned the guard off while reporting
    a reason that is false. `needs_vault` skips only where the vault's best-known
    file is missing: in a fresh clone, or beside some other wiki.
    """
    documents = sorted(_VAULT.glob("*.docx"))
    assert documents, "the vault's own documents are the corpus; an empty one is a broken test, not a skip"
    for source in documents:
        _assert_document_invariant(office.preview(source))


def test_the_documents_own_title_is_not_rendered_as_body_text(tmp_path):
    """`<w:pStyle w:val="Title"/>` had no branch, so the vault's own
    `2026-상반기-운영보고서.docx` rendered its title as an ordinary paragraph --
    indistinguishable from the sentence under it. `Title` is not promoted to a
    heading TAG: the tags are already shifted down two so the dialog owns `h2`,
    and shifting again would collapse Word's levels 3-6 into a single `h6`."""
    source = _docx(
        tmp_path / "titled.docx",
        _paragraph("2026 상반기 보고서", style="Title")
        + _paragraph("작성 2026-08-26", style="Subtitle")
        + _paragraph("본문", style=""),
    )

    preview = office.preview(source)

    assert [block.kind for block in preview.blocks] == ["title", "subtitle", "paragraph"]
    fragment = _fragment(preview)
    assert '<p class="office-title">2026 상반기 보고서</p>' in fragment
    assert '<p class="office-subtitle">작성 2026-08-26</p>' in fragment


def test_a_text_box_puts_its_text_on_the_page_exactly_once(tmp_path):
    """Two independent mechanisms each emitted a text box's text again.

    A text box is `<w:pict><v:textbox><w:txbxContent><w:p>`, and (a)
    `_document_blocks()` drains EVERY element that closes, so the nested
    `<w:p>` became a top-level block of its own -- ahead of the paragraph that
    contains it -- while (b) `_paragraph_runs()` walked `paragraph.iter()` and
    took every `w:r` at any depth, so the same runs were collected AGAIN into
    the containing paragraph with no separator: `before BOXTEXT after`, a
    sentence that is in no document. `<mc:AlternateContent>` doubles both
    halves again, because `<mc:Choice>` and `<mc:Fallback>` carry identical
    copies of the same `<w:txbxContent>`.

    A nested paragraph is a paragraph, so (a) is the half that keeps it; (b)
    stops descending, and the `<mc:Fallback>` copy is dropped where its own
    container closes -- the same reconciliation a `<w:tbl>` does.
    """
    source = _docx(tmp_path / "textbox.docx", _HOSTILE_DOCUMENTS["text boxes in a paragraph"])

    preview = office.preview(source)

    text = [run.text for block in preview.blocks for run in block.runs]
    assert text.count("PICTBOX") == 1
    assert text.count("ALTBOX") == 1
    assert "".join(text) == "PICTBOXbefore  afterALTBOX"


def test_a_table_nested_in_a_cell_stays_in_the_cell_that_holds_it(tmp_path):
    """`_close_table()` treated everything in `pending` the closing table does
    not own as "real body paragraphs that closed while it was open".

    That is true only for the OUTERMOST table. For a nested one the paragraphs
    the INNER table does not own are the OUTER cell's, so they were hoisted to
    the top level and then read AGAIN by `_table_block(outer)` -- the text
    twice -- while the inner table block, appended first, rendered ABOVE the
    table it lives inside and its own content was missing from the outer cell
    (`_cell_pieces()` skipped the nested `<w:tbl>` outright).
    """
    source = _docx(tmp_path / "nested-table.docx", _HOSTILE_DOCUMENTS["a table nested in a table cell"])

    preview = office.preview(source)

    assert [block.kind for block in preview.blocks] == ["table"]
    assert [[cell.text for cell in row] for row in preview.blocks[0].rows] == [["OUTERCELL\nINNER\nAFTERINNER"]]


def test_a_word_table_row_cannot_hold_more_cells_than_the_grid_has(tmp_path):
    """`_table_block()` bounded `len(rows)` and one `<w:gridSpan>` and left the
    third quantity -- how many `<w:tc>` a row has -- with no ceiling at all.

    `office_cells` emits one `<td>` per `Cell`, so the payload is `rows x
    cells-in-row`: 100 rows of 4,000 empty `<w:tc/>` is 400,000 `<td>` out of a
    4,863-byte attachment, with `notes` reporting the document shown whole. An
    empty cell carries no text, so `_MAX_TEXT`/`_MAX_PARAGRAPH_TEXT` see
    nothing and `_MAX_BLOCKS` counts the whole table as one block.
    """
    source = _docx(
        tmp_path / "wide-table.docx", _HOSTILE_DOCUMENTS["a table with more cells in a row than the grid has"]
    )

    preview = office.preview(source)

    (block,) = preview.blocks
    assert [len(row) for row in block.rows] == [office._MAX_COLUMNS] * office._MAX_TABLE_ROWS
    assert _fragment(preview).count("<td") == office._MAX_COLUMNS * office._MAX_TABLE_ROWS


def test_every_word_table_in_one_document_shares_one_cell_budget(tmp_path):
    """`_MAX_TABLE_ROWS` x `_MAX_COLUMNS` bounds ONE table; nothing bounded 400
    of them.

    A table is one block, so 125 tables at the per-table cap is an 18,703-byte
    attachment that rendered 500,000 `<td>` in a 4,621,938-byte fragment, in
    104 MB of heap, with `notes` reporting the document shown whole -- the
    identical "per sheet it multiplies by `_MAX_SHEETS`" mistake `_MAX_CELLS`'
    own comment records, on the other half of the module.
    """
    source = _docx(tmp_path / "many-tables.docx", _HOSTILE_DOCUMENTS["many tables, each at the per-table cap"])

    preview = office.preview(source)

    cells = sum(len(row) for block in preview.blocks for row in block.rows)
    assert cells <= office._MAX_TABLE_CELLS, f"{cells} table cells"
    assert _fragment(preview).count("<td") <= office._MAX_TABLE_CELLS
    assert preview.notes[0] == (
        f"This document's tables hold more cells than a preview draws ({office._MAX_TABLE_CELLS:,}), "
        "so only the beginning is shown."
    )


def test_tables_nested_one_inside_the_next_still_reach_a_cap(tmp_path):
    """`_close_table()` holds its table in `pending` and the OUTER table's
    `_drop_inside()` takes the inner one back out, so `len(blocks) +
    len(pending)` oscillated 0 -> 1 for a chain of nested tables and
    `_MAX_BLOCKS` never fired at all.

    With no cap the per-close cost is quadratic in the depth -- `_drop_inside()`
    re-walks the closing table's whole subtree -- so 16,000 levels was a
    2,122-byte attachment and 78 s of one unauthenticated GET, and
    `_MEMBER_BYTE_LIMIT` allows ~102,000 levels in ~10 KB. `tables` is the
    monotonic count that fixes it: a `<w:tbl>` that closed is a block this walk
    produced, whether or not an outer table later takes it back.

    Written at `_MAX_BLOCKS + 200` levels, which is over the cap and still
    fast on the broken code, so this FAILS rather than hangs.
    """
    depth = office._MAX_BLOCKS + 200
    body = "<w:tbl><w:tr><w:tc>" * depth + "<w:p><w:r><w:t>x</w:t></w:r></w:p>" + "</w:tc></w:tr></w:tbl>" * depth
    source = _docx(tmp_path / "nested.docx", body)

    preview = office.preview(source)

    assert (
        preview.notes[0] == f"This document holds more than {office._MAX_BLOCKS} tables; only the beginning is shown."
    )


def test_a_documents_text_is_bounded_across_the_whole_document(tmp_path):
    """`_MAX_BLOCKS` x `_MAX_PARAGRAPH_TEXT` is 8,000,000 SOURCE characters and
    the fragment emits ESCAPED ones.

    Measured before `_MAX_DOCUMENT_TEXT`: 400 paragraphs of ten 2,000-character
    apostrophe runs is a 17,045-byte attachment and a 21,005,951-character
    fragment, `notes` reporting only that the document is longer than 400
    paragraphs. markupsafe spells `'` as `&#39;`, five characters for one.
    """
    runs = "".join("<w:r><w:t>" + "'" * office._MAX_TEXT + "</w:t></w:r>" for _ in range(10))
    source = _docx(tmp_path / "apostrophes.docx", ("<w:p>" + runs + "</w:p>") * office._MAX_BLOCKS)

    preview = office.preview(source)

    shown = sum(len(run.text) for block in preview.blocks for run in block.runs)
    assert shown <= office._MAX_DOCUMENT_TEXT + office._MAX_PARAGRAPH_TEXT, f"{shown} characters of body text"
    assert len(_fragment(preview)) <= _DOCUMENT_FRAGMENT_CEILING


def test_a_word_table_cells_text_is_charged_to_the_same_document_budget(tmp_path):
    """`_MAX_TABLE_CELLS` x `_MAX_TEXT` is 24 million characters, and a table
    cell went through `_clip()` alone.

    One budget covers paragraphs and cells, so a document made entirely of
    full cells cannot spend more text than one made entirely of paragraphs.
    """
    cell = "<w:tc><w:p><w:r><w:t>" + "W" * office._MAX_TEXT + "</w:t></w:r></w:p></w:tc>"
    body = "<w:tbl>" + ("<w:tr>" + cell * office._MAX_COLUMNS + "</w:tr>") * 10 + "</w:tbl>"

    preview = office.preview(_docx(tmp_path / "fat-cells.docx", body))

    shown = sum(len(cell.text) for block in preview.blocks for row in block.rows for cell in row)
    assert shown <= office._MAX_DOCUMENT_TEXT + office._MAX_TEXT, f"{shown} characters of cell text"
    assert "This document holds more text than a preview shows, so some of it is cut short." in preview.notes


def test_a_byte_capped_document_is_not_told_it_has_too_many_paragraphs(tmp_path):
    """`stopped_early` was one flag for two unrelated caps and the sentence it
    printed named the paragraph one.

    An eight-paragraph `.docx` whose `word/document.xml` passes
    `_MEMBER_BYTE_LIMIT` previews as three paragraphs and was told "This
    document is longer than 400 paragraphs; only the beginning is shown." The
    spreadsheet half split exactly these two apart already (`Sheet.truncated`
    vs `Sheet.capped`).

    The bytes are spent in FEW runs on purpose. This built 40,000 tiny runs a
    paragraph, which is now `_MAX_DOCUMENT_ELEMENTS`' shape rather than this
    one -- and that cap fires first, so the fixture stopped testing the cap it
    is named for. Long `<w:t>` text buys the same 4 MiB in ~2,000 elements, and
    which sentence a reader gets is the whole point of the test.
    """
    runs = "".join(f"<w:r><w:t>{'word ' * 5000}{index}</w:t></w:r>" for index in range(100))
    source = _docx(tmp_path / "heavy.docx", ("<w:p>" + runs + "</w:p>") * 8)

    preview = office.preview(source)

    assert len(preview.blocks) < 8
    assert preview.notes[0] == (
        f"This document stores more data than a preview reads, so reading stopped after {len(preview.blocks)} blocks."
    )
    assert not any("longer than" in note for note in preview.notes)


@pytest.mark.parametrize(
    ("shape", "body"),
    [
        (
            "a table cell",
            "<w:tbl><w:tr><w:tc><w:p><w:pPr>{section}</w:pPr><w:r><w:t>c</w:t></w:r></w:p></w:tc></w:tr></w:tbl>",
        ),
        (
            "a text box",
            '<w:p><w:r><w:pict><v:textbox xmlns:v="urn:schemas-microsoft-com:vml"><w:txbxContent>'
            "<w:p><w:pPr>{section}</w:pPr><w:r><w:t>b</w:t></w:r></w:p>"
            "</w:txbxContent></v:textbox></w:pict></w:r></w:p>",
        ),
        (
            "an mc:Fallback",
            '<w:p><w:r><mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
            "<mc:Choice><w:txbxContent><w:p><w:r><w:t>X</w:t></w:r></w:p></w:txbxContent></mc:Choice>"
            "<mc:Fallback><w:txbxContent><w:p><w:pPr>{section}</w:pPr><w:r><w:t>X</w:t></w:r></w:p>"
            "</w:txbxContent></mc:Fallback></mc:AlternateContent></w:r></w:p>",
        ),
    ],
)
def test_a_paragraph_that_is_not_body_flow_cannot_start_a_section(tmp_path, shape, body):
    """The owner rule (`p -> pPr -> sectPr`, direct child) defeats
    `<w:sectPrChange>` and `<w:pPrChange>` and says nothing about WHERE the
    paragraph is.

    Word starts no section inside a table cell, a text box, or the
    `<mc:Fallback>` copy this same walk discards as the duplicate of
    `<mc:Choice>` -- and end events arrive innermost-first, so such a
    paragraph's `<w:sectPr>` was offered FIRST and won. Measured: a 452-byte
    `.docx` whose body section is Letter/1in and whose `<mc:Fallback>` text box
    carries A4-landscape/0.5in rendered `office-pg-a4-land office-pmv-2
    office-pmh-2` under "The page size is the file's own".
    """
    impostor = (
        '<w:sectPr><w:pgSz w:w="16838" w:h="11906"/>'
        '<w:pgMar w:top="720" w:bottom="720" w:left="720" w:right="720"/></w:sectPr>'
    )
    letter = (
        '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1440" w:bottom="1440" w:left="1440" w:right="1440"/></w:sectPr>'
    )
    source = _docx(tmp_path / "impostor.docx", body.format(section=impostor) + _paragraph("body") + letter)

    preview = office.preview(source)

    assert preview.page_class == "office-pg-letter office-pmv-4 office-pmh-4", shape
    assert not any("divided into several sections" in note for note in preview.notes)


def test_a_page_setup_this_preview_cannot_draw_claims_no_section(tmp_path):
    """ "Every page below uses the first one" and "the file's own page setup
    could not be shown" are contradictory, and shipped side by side.

    `_page_setup()` refuses a paper `office.css` has no rule for, so `page` is
    `None` and the sheet on screen is `.office-doc`'s hard-coded Letter/1in --
    neither the file's first section nor its second.
    """
    unreadable = (
        '<w:sectPr><w:pgSz w:w="20000" w:h="20000"/>'
        '<w:pgMar w:top="1440" w:bottom="1440" w:left="1440" w:right="1440"/></w:sectPr>'
    )
    letter = (
        '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1440" w:bottom="1440" w:left="1440" w:right="1440"/></w:sectPr>'
    )
    body = f"<w:p><w:pPr>{unreadable}</w:pPr><w:r><w:t>one</w:t></w:r></w:p>" + _paragraph("two") + letter

    preview = office.preview(_docx(tmp_path / "no-paper.docx", body))

    assert preview.page_class == ""
    assert (
        "The page size and margins are this preview's own; the file's own page setup could not be shown."
        in preview.paper_notes
    )
    assert not any("every page below uses the first one" in note for note in preview.notes)


def test_a_non_breaking_hyphen_is_a_hyphen_and_a_soft_one_is_not(tmp_path):
    """`<w:noBreakHyphen/>` is what Word writes for Ctrl+Shift+Hyphen and it is
    a VISIBLE hyphen.

    Dropping it joined the runs either side into `email` for a paragraph that
    reads `e-mail` -- a word that appears nowhere in the document, which is the
    error the `<w:br w:type="page">` argument in `_run_text()` already refuses.
    `<w:softHyphen/>` stays dropped: that one is invisible unless the line
    breaks there.
    """
    body = (
        "<w:p><w:r><w:t>e</w:t><w:noBreakHyphen/><w:t>mail</w:t></w:r></w:p>"
        "<w:p><w:r><w:t>다</w:t><w:softHyphen/><w:t>음</w:t></w:r></w:p>"
    )

    preview = office.preview(_docx(tmp_path / "hyphen.docx", body))

    assert ["".join(run.text for run in block.runs) for block in preview.blocks] == ["e-mail", "다음"]


def test_a_document_of_exactly_the_block_cap_is_shown_whole_and_keeps_its_page(tmp_path):
    """The cap fired on the element that brought the count TO `_MAX_BLOCKS`,
    not past it, and both consequences are visible to a reader.

    A document of exactly 400 paragraphs was told "This document is longer than
    400 paragraphs; only the beginning is shown" -- neither half true -- and,
    because the walk returned on its own last paragraph, it never drained the
    body-level `<w:sectPr>` that is the next element along, so a page setup one
    element away and fully readable came back as "The page size and margins are
    this preview's own". The same off-by-one `Sheet.truncated` was split out to
    fix on the spreadsheet half: the ARRIVAL of a block this reader will not
    render is what makes the note true.
    """
    a4_land = _sect('w:w="16838" w:h="11906"', 'w:top="720" w:right="720" w:bottom="720" w:left="720"')
    exact = _docx(
        tmp_path / "exact.docx",
        "".join(_paragraph(f"p{index}") for index in range(office._MAX_BLOCKS)) + a4_land,
    )
    over = _docx(
        tmp_path / "over.docx",
        "".join(_paragraph(f"p{index}") for index in range(office._MAX_BLOCKS + 1)) + a4_land,
    )

    exact_preview, over_preview = office.preview(exact), office.preview(over)

    assert len(exact_preview.blocks) == office._MAX_BLOCKS
    assert not [note for note in exact_preview.notes if "longer than" in note], exact_preview.notes
    assert exact_preview.page_class == "office-pg-a4-land office-pmv-2 office-pmh-2"
    # And the document that really is longer still says so -- and still loses
    # the setup it never reached, which is the stated cost of first-wins.
    assert len(over_preview.blocks) == office._MAX_BLOCKS
    assert [note for note in over_preview.notes if "longer than" in note]
    assert over_preview.page_class == ""


def test_a_list_is_a_real_list_and_its_nesting_comes_from_ilvl(tmp_path):
    """`<div class="office-li">` per item is not a list: a screen reader is
    told nothing about depth that a sighted reader reads off the indent. The
    depth is `<w:numPr><w:ilvl>`, which Word writes and this reader ignored."""
    source = _docx(
        tmp_path / "nested.docx",
        _list_item("one", level="0")
        + _list_item("one a", level="1")
        + _list_item("one a i", level="2")
        + _list_item("two", level="0"),
    )

    preview = office.preview(source)

    (block,) = preview.blocks
    assert block.kind == "list"
    assert [item.runs[0].text for item in block.items] == ["one", "two"]
    assert [item.runs[0].text for item in block.items[0].children] == ["one a"]
    assert [item.runs[0].text for item in block.items[0].children[0].children] == ["one a i"]
    fragment = _fragment(preview)
    assert fragment.count('<ul class="office-list"') == 3
    assert '<div class="office-li"' not in fragment


@pytest.mark.parametrize(
    ("value", "expected"),
    [("0", 0), ("8", 8), ("999", 8), ("999999999", 0), ("-5", 0), ("9" * 4400, 0), ("&lt;script&gt;", 0), ("", 0)],
)
def test_a_list_level_is_a_depth_a_word_list_could_have(tmp_path, value, expected):
    """The regex is the bound, not `int()`. `int("9" * 4400)` RAISES (CPython
    refuses past 4,300 digits) and was a 500 out of an unauthenticated GET the
    last two times this module read a number without a pattern in front of it;
    `int("999999999")` succeeds and is not a nesting depth either. Both are
    level 0, which is the branch an item with no `<w:numPr>` already takes."""
    source = _docx(tmp_path / "lvl.docx", _list_item("root") + _list_item("x", level=value))

    blocks = office._document_blocks(zipfile.ZipFile(source).open("word/document.xml"))[0]

    assert blocks[1].level == expected


def test_a_page_break_breaks_the_line_it_is_on_and_draws_no_page(tmp_path):
    r"""A `<w:br w:type="page">` has two effects in Word and this preview keeps
    exactly one of them. It ENDS THE LINE, which is text the file contains, and
    it starts a new sheet, which this preview never draws -- `notes` says so
    and there is no `<hr>` anywhere.

    Both halves have been wrong here, in opposite directions:

    * mapping it to `"\n"` unconditionally left a break at the head of a
      paragraph as a leading blank line under `pre-wrap`, and a paragraph
      holding nothing else as a phantom blank paragraph spending one of
      `_MAX_BLOCKS`. `_trim_runs()` closes that -- it is Word's blank line in
      the shape a `<w:br>` writes it.
    * dropping it entirely -- the fix for the above -- INVENTED A WORD. Word
      writes Ctrl+Enter as `<w:r>before</w:r><w:r><w:br w:type="page"/></w:r>
      <w:r>after</w:r>`, so dropping the break rendered `beforeafter`, one
      word that appears nowhere in the document. A fabricated word is worse
      than a stray newline, and this is the assertion that says so.
    """
    source = _docx(tmp_path / "broken.docx", _HOSTILE_DOCUMENTS["page breaks in every position"])

    preview = office.preview(source)

    texts = ["".join(run.text for run in block.runs) for block in preview.blocks]
    # Between two runs and inside one run: a separator, never a join.
    assert texts == ["1. 개요", "before\nafter", "left\nright", "2. 부문별 실적"], texts
    # The paragraph that was ONLY a page break is Word's blank line and costs
    # no block; the break at the head of the heading costs no leading newline.
    assert len(preview.blocks) == 4
    assert preview.outline[1].text == "2. 부문별 실적"
    # And no page boundary is drawn for any of them.
    assert "<hr" not in _fragment(preview)


def test_the_outline_costs_no_more_than_the_outline_is_allowed_to_be(tmp_path):
    """The eighth round of this module's bug class, and the first one whose
    output was byte-identical to the fixed version's.

    `_MAX_TEXT` clips each RUN to 2,000 characters; nothing bounds the NUMBER
    of runs in one paragraph but `_MEMBER_BYTE_LIMIT`, so 4 MiB of
    `<w:r><w:t>` is a single heading of ~3.8M characters out of a 9.8 KB
    attachment. `" ".join("".join(run.text for run in block.runs).split())`
    built all of it and then kept 80 characters: measured, `office.preview()`
    went 0.034 s / 4.8 MB to **0.333 s / 58.1 MB**, of which `_outline()`
    alone was 0.307 s / 54.0 MB, in the one process that serves the wiki, on
    an unauthenticated GET.

    Asserted as an allocation ceiling and not a stopwatch -- the same choice
    `test_a_merge_is_counted_not_built` makes -- so it fails rather than hangs
    and says nothing about this machine's speed.
    """
    source = _docx(tmp_path / "runs.docx", _HOSTILE_DOCUMENTS["one heading made of thousands of runs"])
    assert source.stat().st_size < 20_000, "the point is that this is a small file"

    preview = office.preview(source)

    # The runs are now clipped by `_MAX_PARAGRAPH_TEXT` as well, which is the
    # ROUND-NINE bound and a different one: it stops the paragraph reaching the
    # template at all, where this test's bound stops the outline projecting it.
    # Both still have to hold, and this is the one that fails if `_outline()`
    # goes back to building before it clips -- 10 runs of 2,000 characters is
    # still 250x the row it produces.
    assert 2 <= len(preview.blocks[0].runs) <= office._MAX_PARAGRAPH_TEXT // office._MAX_TEXT + 1
    assert len(preview.outline[0].text) == office._MAX_OUTLINE_TEXT + 1, "the row is what it always was"
    assert _peak_bytes(lambda: office._outline(preview.blocks)) <= _OUTLINE_COST_CEILING


def test_a_heading_that_is_only_whitespace_is_a_blank_line_not_an_outline_row(tmp_path):
    r"""An outline row is an `<a href="#office-hN">` inside a `navigation`
    landmark, so a heading whose text collapses to nothing was a link with no
    accessible name -- and `_paragraph_block` dropped only a heading with NO
    runs, while a run holding one space is truthy. Four whitespace headings
    gave four such rows, i.e. a whole pane of unnamed links, and they counted
    toward the two-heading threshold that decides whether there is a pane at
    all. `str.split()` treats a non-breaking space as whitespace, so a Word
    heading holding only ` ` -- an ordinary thing in a hand-formatted
    report -- hits this too.
    """
    source = _docx(tmp_path / "blank-headings.docx", _HOSTILE_DOCUMENTS["headings that are only whitespace"])

    preview = office.preview(source)

    assert [block.kind for block in preview.blocks] == ["heading", "heading"]
    assert [entry.text for entry in preview.outline] == ["Real", "Also real"]
    fragment = _fragment(preview)
    assert "></a>" not in fragment, "an anchor with no accessible name"
    assert '<a href="#office-h1">Real</a>' in fragment


def test_a_table_cells_text_is_charged_to_the_document_budget_once(tmp_path):
    """The document's text budget is spent in the unit the FRAGMENT emits, and
    for a table it was spent twice per character.

    Every `<w:p>` closes, so every `<w:p>` inside a `<w:tc>` reaches
    `_paragraph_block()` and is charged -- and `_close_element()`'s `<w:tc>`
    arm then throws that block away, because `_table_block()` re-reads the same
    characters off the tree through `_cell_pieces()`. Measured before the
    refund: this 100-row table, 190,000 characters against a 200,000 budget,
    emitted **100** of them under a note saying only that "some of it is cut
    short", while the identical characters written as plain paragraphs emitted
    all of them. A reader could not tell the file was well inside the limit.

    Both halves are asserted, because the fix has two ways to be wrong: refund
    too little and the table collapses, refund too much and the budget stops
    binding. 1,900 x 100 is 190,000, which is under `office._MAX_DOCUMENT_TEXT`
    (200,000); 1,900 x 200 is 380,000, which is not.
    """
    text = "x" * 1900
    cell_row = f"<w:tr><w:tc><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:tc></w:tr>"

    inside = office.preview(_docx(tmp_path / "inside.docx", f"<w:tbl>{cell_row * 100}</w:tbl>"))

    assert sum(len(cell.text) for row in inside.blocks[0].rows for cell in row) == 190_000
    assert not [note for note in inside.notes if "more text than a preview shows" in note]

    # And the same characters as paragraphs, which is the comparison that made
    # the defect visible: one shape must not be able to show 190,000 while the
    # other shows 100.
    paragraphs = office.preview(_docx(tmp_path / "paras.docx", _paragraph(text) * 100))

    assert sum(len(run.text) for block in paragraphs.blocks for run in block.runs) == 190_000

    # The budget still binds: two of those tables' worth of text is past it,
    # and the cut is reported.
    over = office.preview(_docx(tmp_path / "over.docx", f"<w:tbl>{cell_row * 100}</w:tbl>" + _paragraph(text) * 100))

    emitted = sum(
        len(cell.text) for block in over.blocks if block.kind == "table" for row in block.rows for cell in row
    )
    emitted += sum(len(run.text) for block in over.blocks if block.kind != "table" for run in block.runs)
    assert emitted <= office._MAX_DOCUMENT_TEXT + office._MAX_TEXT, emitted
    assert [note for note in over.notes if "more text than a preview shows" in note]


def test_a_word_table_cell_is_clipped_before_it_is_built_not_after(tmp_path):
    """`_clip()` is a bound on the RESULT, so the `"\\n".join(...)` in front of
    it built every character the file put in a cell before anything looked at
    how many of them a cell shows. Same shape as `_outline()`'s and older than
    it: a single `<w:p>` in a `<w:tc>` is bounded only by
    `_MEMBER_BYTE_LIMIT`, so one 9.8 KB attachment made this join a 3.8M-
    character string in order to keep 2,000. Measured end to end on that
    fixture: 8.50 MB against 4.89 MB, and it is clause (6) of the document
    invariant that separates them -- the cell's TEXT is identical either way.
    """
    source = _docx(tmp_path / "fat-cell.docx", _HOSTILE_DOCUMENTS["a table cell made of thousands of runs"])
    assert source.stat().st_size < 20_000, "the point is that this is a small file"

    peak = _peak_bytes(lambda: office.preview(source))
    preview = office.preview(source)

    assert len(preview.blocks[0].rows[0][0].text) == office._MAX_TEXT + 1, "the cell shows what it always showed"
    assert peak <= _DOCUMENT_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"


def test_the_outline_is_server_rendered_and_works_with_the_script_dead(tmp_path):
    """The pane is real markup, not something the script builds: fetch
    `/assets/{path}/preview` on its own and it is a `navigation` landmark
    holding an ordered list of anchors that resolve. `<details open>`, the
    `sidebar_tree` rule -- the un-scripted state is the complete one."""
    source = _docx(
        tmp_path / "outlined.docx",
        "".join(_paragraph(f"Section {index}", style=f"Heading{1 + index % 3}") for index in range(6)),
    )

    fragment = _fragment(office.preview(source))

    assert '<nav class="office-outline" aria-label="Document outline">' in fragment
    assert '<details class="office-outline-box" open>' in fragment
    assert fragment.count('<a href="#office-h') == 6
    assert '<h3 id="office-h1" class="office-h office-h1">Section 0</h3>' in fragment


def test_an_outline_row_names_the_heading_it_points_at(tmp_path):
    """The `id` and the `href` are the same number because ONE piece of code
    mints it (`office._with_anchors`), not because a macro's `loop.index0` and
    an outline entry happen to iterate the same list. Two headings with
    identical text are still two distinct rows -- which is the other reason the
    anchor is a counter rather than a slug of the text."""
    source = _docx(tmp_path / "dupes.docx", _paragraph("같은 제목", style="Heading1") * 3)

    preview = office.preview(source)

    assert [entry.anchor for entry in preview.outline] == [1, 2, 3]
    fragment = _fragment(preview)
    assert fragment.count('id="office-h2"') == 1
    assert fragment.count('href="#office-h2"') == 1


def test_the_outline_is_bounded_in_the_bytes_it_adds_not_in_the_headings_it_has(tmp_path):
    """The outline is a SECOND COPY of every heading, so unbounded it doubles
    the response: measured at +358,404 bytes on a 357,841-byte Korean fragment
    (+100.2%). Clipping the text alone still leaves +112,734. Both bounds
    together hold it to a constant, and `notes` says when the row cap bit."""
    long_heading = "가" * 400
    source = _docx(
        tmp_path / "huge-outline.docx",
        "".join(_paragraph(f"{index} {long_heading}", style="Heading1") for index in range(400)),
    )

    preview = office.preview(source)
    fragment = _fragment(preview)

    assert len(preview.outline) == office._MAX_OUTLINE_ROWS
    assert all(len(entry.text) <= office._MAX_OUTLINE_TEXT + 1 for entry in preview.outline)
    assert any(str(office._MAX_OUTLINE_ROWS) in note for note in preview.notes)
    # The outline's whole contribution, against the page it sits beside.
    outline_bytes = len(fragment.encode()) - len(
        _fragment(office.Preview(kind="document", blocks=preview.blocks, notes=preview.notes)).encode()
    )
    assert outline_bytes < 40_000, outline_bytes


def test_a_document_with_one_heading_gets_no_outline_column(tmp_path):
    """An "outline" of one row is a list of one and a column of dead space
    beside the page. It is also the shape that broke the two-column CSS: a bare
    `grid-template-columns` rule squeezed the sheet to a 200px strip, which is
    why the rule is gated on `:has(.office-outline)` and why the absence has to
    be a property of the MARKUP rather than of the stylesheet."""
    source = _docx(tmp_path / "single.docx", _paragraph("Only", style="Heading1") + _paragraph("body"))

    fragment = _fragment(office.preview(source))

    assert "office-outline" not in fragment
    assert "<h3" in fragment


def test_the_notes_track_which_of_the_two_states_the_reader_is_looking_at(tmp_path):
    r"""The note that had to be replaced, and the shape of its replacement.

    "Pages are not shown: a Word file does not record where its pages break."
    became false the moment a boundary was drawn, and deleting a caveat that
    was not fixed is the one option that was never available. What replaces it
    is three groups, because the fragment can be in either of two states and
    only one sentence is true of each:

    * `notes` -- true either way (the page setup, the author's own page break,
      colours, hyperlinks, list markers).
    * `flat_notes` -- true while the document is one continuous sheet, which is
      what the SERVER sends and what a reader with a dead script keeps forever.
    * `paged_notes` -- true only once `office_preview.js` has actually laid
      pages out. Shipped `hidden`; the script reveals them and removes the flat
      one at the moment it paginates.

    Shipping "these are this preview's pages" unconditionally would put a claim
    about pages next to a document that has none in exactly the state -- a
    broken script -- where nobody is left to correct it.
    """
    source = _docx(tmp_path / "noted.docx", _paragraph("h", style="Heading1") + _list_item("item"))

    preview = office.preview(source)

    assert "Pages are not shown here: this is one continuous sheet." in preview.flat_notes
    assert any("this preview's pages" in note for note in preview.paged_notes)
    assert not any("page" in note and "preview's pages" in note for note in preview.notes)
    # The author's own `<w:br w:type="page">` is still not drawn as a boundary,
    # and that caveat survived rather than being deleted with the old one.
    assert "A page break the author inserted ends its line, but is not drawn as a page boundary." in preview.notes
    assert any("numbering is not read" in note for note in preview.notes)

    fragment = _fragment(preview)

    # The un-scripted state ships COMPLETE and the scripted one ships hidden,
    # the same rule `office_sheets` follows with its panes and its tab strip.
    assert '<li class="office-note-flat">' in fragment
    assert '<li class="office-note-paged" hidden>' in fragment


def _sect(
    size: str, margins: str = 'w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"', *, revoked: str = ""
) -> str:
    """A `<w:sectPr>` with both attribute strings passed through VERBATIM, so a
    hostile value reaches the parser exactly as a file would write it.

    `revoked` is a `<w:sectPr>` to bury in a `<w:sectPrChange>` inside this
    one -- the shape Word writes with Track Changes on, and the reason a
    `<w:sectPr>` cannot be recognised by its own tag: the nested one holds the
    setup the author REPLACED and closes FIRST."""
    change = f'<w:sectPrChange w:id="1" w:author="reviewer" w:date="2026-08-27T00:00:00Z">{revoked}</w:sectPrChange>'
    return f"<w:sectPr><w:pgSz {size}/><w:pgMar {margins}/>{change if revoked else ''}</w:sectPr>"


_LETTER = 'w:w="12240" w:h="15840"'

#: Page setups this preview must refuse, each falling back to its own sheet.
#: Nothing here may raise, hang, or reach layout. The first four are the shapes
#: a bare `int()` accepts and no OOXML writer produces; the middle group is what
#: makes a paginator's divisor zero or negative; the last group is a page this
#: module simply has no paper for, which is a refusal and not a failure.
_HOSTILE_PAGE_SETUPS = {
    "a width of four thousand digits": _sect(f'w:w="{"9" * 4000}" w:h="15840"'),
    # 4,400 digits is past CPython's int/str limit, so a bare `int()` here is a
    # `ValueError` out of an unauthenticated GET -- this module's round-eight
    # lesson, arriving through a new attribute.
    "a height past what int() will parse": _sect(f'w:w="12240" w:h="{"9" * 4400}"'),
    "fullwidth digits": _sect('w:w="１２２４０" w:h="15840"'),
    "arabic-indic digits": _sect('w:w="١٢٢٤٠" w:h="15840"'),
    "underscored digits": _sect('w:w="1_2_2_4_0" w:h="15840"'),
    "whitespace-padded digits": _sect('w:w="  12240  " w:h="15840"'),
    "a schema-legal inch measure": _sect('w:w="8.5in" w:h="11in"'),
    "a fractional twip": _sect('w:w="12240.5" w:h="15840"'),
    "an empty width": _sect('w:w="" w:h="15840"'),
    "a zero page": _sect('w:w="0" w:h="0"'),
    "a negative page": _sect('w:w="-12240" w:h="-15840"'),
    "margins wider than the page": _sect(_LETTER, 'w:top="1440" w:right="6000" w:bottom="1440" w:left="6000"'),
    "margins exactly the page": _sect(_LETTER, 'w:top="7920" w:right="6120" w:bottom="7920" w:left="6120"'),
    "margins taller than the page": _sect(_LETTER, 'w:top="8000" w:right="1440" w:bottom="8000" w:left="1440"'),
    "a margin past what the stylesheet has": _sect(
        _LETTER, 'w:top="1440" w:right="4320" w:bottom="1440" w:left="4320"'
    ),
    "top and bottom margins that differ": _sect(_LETTER, 'w:top="1440" w:right="1440" w:bottom="720" w:left="1440"'),
    "no pgSz at all": '<w:sectPr><w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/></w:sectPr>',
    "no pgMar at all": f"<w:sectPr><w:pgSz {_LETTER}/></w:sectPr>",
    # A page far larger than any paper this preview has. It used to be refused
    # by a 1in..22in range gate; that gate was provably inert (every dimension
    # `_PAPERS` can accept was strictly inside it) and is gone, so what refuses
    # this now is the paper match itself -- which is the point of keeping the
    # fixture.
    "a page larger than any paper this preview has": _sect('w:w="31681" w:h="31681"'),
    "a paper this preview has no sheet for": _sect('w:w="10000" w:h="13000"'),
    # THE PAIR CHECK's own fixture, and the only shape that reaches it: every
    # value here is individually inside its range -- A5 is paper this preview
    # has, and 2in is a margin the stylesheet has a rule for -- and the two
    # together leave a 175px column. What each margin is says nothing about
    # what they leave behind, and what they leave behind is the number a
    # paginator divides by.
    "the widest margins the stylesheet has, on the smallest paper it has": _sect(
        'w:w="8391" w:h="11906"', 'w:top="2880" w:right="2880" w:bottom="2880" w:left="2880"'
    ),
    # A LIVE setup this preview has no paper for, with a perfectly good one
    # buried in the tracked change beside it. The revoked copy must not be
    # promoted just because the live one was refused: falling back is a
    # statement about the file's CURRENT page setup, and "the page size is the
    # file's own" would be false in the one direction that matters if a
    # cancelled setup could stand in for it.
    "a paper this preview has no sheet for, with a usable one revoked beside it": _sect(
        'w:w="10000" w:h="13000"', revoked=_sect(_LETTER)
    ),
}


@pytest.mark.parametrize("shape", sorted(_HOSTILE_PAGE_SETUPS))
def test_a_page_setup_this_preview_cannot_draw_falls_back_and_says_so(tmp_path, shape):
    r"""Every quantity read out of `<w:sectPr>` is bounded BEFORE `int()` sees
    it, and a page setup that survives the bounds but is not paper this
    preview has falls back WHOLE -- never clamped.

    Two reasons it is a refusal and not a clamp. A clamped margin is a third
    number that is neither the file's nor the preview's, and there is no note
    that describes it truthfully. And the pair check (`w - left - right`) is
    the one bound that actually stops something: that difference is what any
    "how many pages is this" computation DIVIDES by, and `<w:pgMar
    w:left="6000" w:right="6000"/>` on ordinary Letter paper is one attribute
    away from an ordinary file -- with a naive reader it makes the column
    negative and the paginator does not terminate.

    Asserted as "no class reaches the fragment, and the note says the sheet is
    this preview's own", plus an allocation ceiling, so it fails rather than
    hangs.
    """
    source = _docx(tmp_path / "hostile-page.docx", _paragraph("body") + _HOSTILE_PAGE_SETUPS[shape])

    preview = None

    def read():
        nonlocal preview
        preview = office.preview(source)

    peak = _peak_bytes(read)

    assert preview.page_class == "", f"{shape} reached the stylesheet as {preview.page_class!r}"
    assert (
        "The page size and margins are this preview's own; the file's own page setup could not be shown."
        in preview.paper_notes
    )
    assert peak <= _DOCUMENT_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"
    fragment = _assert_document_invariant(preview)
    assert 'class="office-page"' in fragment


@pytest.mark.parametrize(
    ("size", "margins", "expected"),
    [
        # The vault's own report, and the inaccuracy this round fixes: Letter
        # with 1in top/bottom and 1.25in sides, rendered until now at 1in.
        (
            _LETTER,
            'w:top="1440" w:right="1800" w:bottom="1440" w:left="1800"',
            "office-pg-letter office-pmv-4 office-pmh-5",
        ),
        # A4 landscape as Word writes it: `w`/`h` already swapped, which is
        # why `w:orient` is not read at all.
        (
            'w:w="16838" w:h="11906"',
            'w:top="1134" w:right="1134" w:bottom="1134" w:left="1134"',
            "office-pg-a4-land office-pmv-3 office-pmh-3",
        ),
        (
            'w:w="11906" w:h="16838"',
            'w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"',
            "office-pg-a4 office-pmv-4 office-pmh-4",
        ),
        (
            'w:w="12240" w:h="20160"',
            'w:top="720" w:right="720" w:bottom="720" w:left="720"',
            "office-pg-legal office-pmv-2 office-pmh-2",
        ),
        # A writer that disagrees about A4 by a twip is still writing A4.
        (
            'w:w="11907" w:h="16840"',
            'w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"',
            "office-pg-a4 office-pmv-4 office-pmh-4",
        ),
        # `w:orient` is unread, so a value chosen to reach an attribute reaches
        # nothing -- and a landscape claim that contradicts portrait dimensions
        # has no resolution to get wrong.
        (
            'w:w="12240" w:h="15840" w:orient="&lt;script&gt;alert(1)&lt;/script&gt;"',
            'w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"',
            "office-pg-letter office-pmv-4 office-pmh-4",
        ),
        # Word writes a negative body margin when a header overlaps the text.
        # `w:top` is `ST_SignedTwipsMeasure`, so it is a margin of nothing --
        # and 0 quantizes out of the stylesheet's range, so this falls back.
        (_LETTER, 'w:top="-720" w:right="1440" w:bottom="-720" w:left="1440"', ""),
    ],
)
def test_the_paper_is_the_files_own_page_setup_quantized_to_a_sheet_this_preview_has(tmp_path, size, margins, expected):
    r"""`<w:sectPr><w:pgSz>`/`<w:pgMar>` ARE in the file -- unlike where its
    pages break -- and refusing to read them made the FIXED US-Letter sheet the
    less truthful of the two options: a file that says A4 landscape rendered
    portrait, and once boundaries are drawn a wrong page size is a wrong page
    COUNT on screen rather than a typographic slip.

    What reaches the fragment is a CLASS LIST out of a closed set, never a
    number. The file's dimensions choose WHICH of `office.css`'s hand-written
    rules applies; the margins are rounded to a quarter inch inside 1..8 steps.
    So the alternative -- `style="--page-w:816;..."` -- never arises, and it is
    the one shape that would matter: Jinja's autoescape closes the HTML
    container completely and provides nothing whatever inside a CSS one.
    """
    source = _docx(tmp_path / "geometry.docx", _paragraph("body") + _sect(size, margins))

    preview = office.preview(source)

    assert preview.page_class == expected
    fragment = _assert_document_invariant(preview)
    assert (f'class="office-page {expected}"' if expected else 'class="office-page"') in fragment


@pytest.mark.parametrize(
    ("size", "expected"),
    [
        # A4 is 11906 x 16838. The tolerance is 30 twips -- two pixels -- and
        # every number below is written out rather than computed from
        # `office._PAPER_TOLERANCE_TWIPS`, because a test that derives its
        # inputs from the constant it pins moves with the constant and pins
        # nothing. Both mutations left the whole suite green before this
        # existed: at 3 the first two rows fall back, at 300 the last three
        # are drawn as A4.
        ('w:w="11936" w:h="16868"', "office-pg-a4 office-pmv-4 office-pmh-4"),
        ('w:w="11876" w:h="16808"', "office-pg-a4 office-pmv-4 office-pmh-4"),
        ('w:w="11937" w:h="16868"', ""),
        ('w:w="11936" w:h="16869"', ""),
        ('w:w="11875" w:h="16808"', ""),
    ],
    ids=["+30 both", "-30 both", "+31 wide", "+31 tall", "-31 wide"],
)
def test_the_paper_tolerance_is_two_pixels_and_not_a_twip_more(tmp_path, size, expected):
    """With the 1in..22in range gate gone (it could never change an answer),
    `_PAPER_TOLERANCE_TWIPS` is the ONLY thing between a file-declared
    `<w:pgSz>` and a paper class the stylesheet lays out with -- and a page
    admitted by a loose tolerance is not drawn at the file's size, it is drawn
    on the stylesheet's sheet under a note saying the page size is the file's
    own. That is the third number `_page_setup()` refuses to invent, arriving
    through the one gate that paragraph does not guard, and the client
    paginator then divides by the wrong measure, so the "Preview page N of M"
    captions are wrong too.

    Pinned in BOTH directions: a writer that disagrees about A4 by up to two
    pixels is still writing A4; one that disagrees by one twip more is a paper
    this preview has no sheet for and falls back whole.
    """
    margins = 'w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"'
    source = _docx(tmp_path / "tolerance.docx", _paragraph("body") + _sect(size, margins))

    preview = office.preview(source)

    assert preview.page_class == expected
    if not expected:
        assert (
            "The page size and margins are this preview's own; the file's own page setup could not be shown."
            in preview.paper_notes
        )


def test_the_paper_classes_office_py_can_emit_all_have_a_rule_in_office_css():
    """The closed set lives in two files and has to agree in both.

    `office.py` picks a class name; `office.css` is where the only numbers are.
    A paper added to `_PAPERS` with no rule beside it renders at the default
    sheet while `notes` says the page size is the file's own -- a false fact on
    screen produced by a set that drifted, which is exactly the failure mode
    the enumerated `_DOCUMENT_ATTRIBUTE_SHAPES` exists to prevent on the other
    side.
    """
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")

    for paper in office._PAPERS:
        assert f".office-pg-{paper} " in office_css, f"office.py can emit office-pg-{paper} and office.css has no rule"
    for steps in range(office._MIN_MARGIN_STEPS, office._MAX_MARGIN_STEPS + 1):
        assert f".office-pmv-{steps} " in office_css
        assert f".office-pmh-{steps} " in office_css
    # And nothing in the stylesheet claims a paper Python cannot choose.
    assert set(re.findall(r"\.office-pg-([a-z0-9-]+) ", office_css)) == set(office._PAPERS)


def test_the_first_section_wins_and_a_block_cap_cannot_change_the_paper(tmp_path):
    r"""A `.docx` may carry several `<w:sectPr>`, and which one is taken is not
    a matter of taste.

    Word stores every section's geometry but the last on the LAST PARAGRAPH of
    that section (`<w:pPr><w:sectPr>`), and the last one as the final child of
    `<w:body>`. So the body-level element of a single-section document is at
    the very END of the part -- which means LAST-WINS gives the same file a
    different page size depending on whether the walk hit `_MAX_BLOCKS`: a cap
    deciding a paper size, and a page count with it.

    First-wins is section 1's own setup, it is exactly one `_page_setup()` call
    however many sections the file declares, and it is stable under truncation.
    The cost is stated rather than hidden: a single-section document long
    enough to hit the cap never reaches its geometry and falls back -- it
    already carries "only the beginning is shown", and the geometry note sits
    beside it.
    """
    two = (
        _paragraph("section one")
        + "<w:p><w:pPr>"
        + _sect('w:w="16838" w:h="11906"')
        + "</w:pPr></w:p>"
        + _paragraph("section two")
        + _sect(_LETTER)
    )
    source = _docx(tmp_path / "sections.docx", two)
    # Long enough that the cap bites several chunks before the body-level
    # `<w:sectPr>` is ever fed to the parser -- the walk stops READING, which
    # is the property that makes the cap cheap and the reason it can outrun
    # the one element that carries the geometry.
    long = _docx(
        tmp_path / "long.docx",
        "".join(_paragraph(f"p{n} " + "본문" * 100) for n in range(office._MAX_BLOCKS * 8)) + _sect(_LETTER),
    )

    preview = office.preview(source)
    truncated = office.preview(long)

    assert preview.page_class.startswith("office-pg-a4-land"), "the first section's paper, not the body-level one"
    assert "This file changes its page setup part-way through; every page below uses the first one." in preview.notes
    # A single-section document past the cap never reaches its own `sectPr`,
    # and the note it gets is the fallback one rather than a wrong claim.
    assert truncated.page_class == ""
    assert any("only the beginning is shown" in note for note in truncated.notes)
    assert (
        "The page size and margins are this preview's own; the file's own page setup could not be shown."
        in truncated.paper_notes
    )


@pytest.mark.parametrize("owner", ["body", "paragraph", "paragraph properties"])
def test_a_page_setup_the_author_revoked_is_not_the_paper_this_preview_draws(tmp_path, owner):
    r"""A `<w:sectPr>` cannot be recognised by its own tag, because it NESTS.

    `<w:sectPrChange>` -- what Word writes with Track Changes on -- legally
    contains a whole `<w:sectPr>` holding the setup the author REPLACED, and
    `drain()` reports end events innermost-first, so "the first `<w:sectPr>`
    this walk drains wins" took the revoked one. Measured before the fix: a
    document whose live setup is A4 landscape with 0.5in margins, carrying a
    `<w:sectPrChange>` with the old Letter/1in setup, rendered
    `office-pg-letter office-pmv-4 office-pmh-4` -- the wrong paper, the wrong
    measure and so a wrong "Preview page N of M" -- under a note reading "The
    page size is the file's own". That is precisely the false-fact-on-screen
    this whole design exists to refuse, arriving through a revision record.

    The rule is about the OWNER, not the element: a `<w:sectPr>` is a section
    where a section may legally live, as a child of `<w:body>` or under a
    paragraph's own `<w:pPr>`, and `find()` from the owner cannot see a
    revision copy at all.

    The third case is why the owner is the `<w:p>` and not the `<w:pPr>`.
    Offering every element whose local name is `pPr` is the identical defeat
    one level up: `<w:pPrChange>` is the paragraph-properties revision record
    and legally contains a whole `<w:pPr>`, which no schema check here
    distinguishes from a real one, so a `<w:sectPr>` placed inside it was
    offered by a legitimate owner, drained first (innermost-first again) and
    won -- `office-pg-letter office-pmv-4 office-pmh-4` for a live A4
    landscape document, under "The page size is the file's own". Each of the
    three is a shape Word really writes.
    """
    a4_land = ('w:w="16838" w:h="11906"', 'w:top="720" w:right="720" w:bottom="720" w:left="720"')
    live = _sect(*a4_land, revoked=_sect(_LETTER))
    revised = f"<w:pPrChange><w:pPr>{_sect(_LETTER)}</w:pPr></w:pPrChange>"
    if owner == "body":
        body = _paragraph("body") + live
    elif owner == "paragraph":
        # Section 1's setup, where Word puts every section's but the last: on
        # that section's last paragraph. The document's own final section
        # declares the same geometry, so nothing here CHANGES the page setup
        # -- only the revision record claims a different one.
        body = f"<w:p><w:pPr>{live}</w:pPr></w:p>" + _paragraph("body") + _sect(*a4_land)
    else:
        body = f"<w:p><w:pPr>{revised}</w:pPr><w:r><w:t>body</w:t></w:r></w:p>" + _sect(*a4_land)
    source = _docx(tmp_path / f"revoked-{owner.replace(' ', '-')}.docx", body)

    preview = office.preview(source)

    assert preview.page_class == "office-pg-a4-land office-pmv-2 office-pmh-2", "the revoked setup reached the sheet"
    # And the revision copy is not a SECTION either, so it cannot produce the
    # "this file changes its page setup part-way through" note on a file whose
    # author changed the setup once and left one setup behind.
    assert not any("changes its page setup" in note for note in preview.notes)
    if owner == "body":
        assert not any("divided into several sections" in note for note in preview.notes)
    _assert_document_invariant(preview)


def test_the_page_setup_note_reports_a_difference_that_was_seen_and_not_a_count(tmp_path):
    r"""`sections > 1` is a count, and "this file changes its page setup
    part-way through" is a claim about the setups themselves.

    They are not the same statement, and the gap is the COMMON case rather
    than an exotic one: a continuous section break -- the ordinary way a
    `.docx` changes column count mid-page -- copies the page setup verbatim,
    so every such file was told its page setup changes when it does not. A
    note that says something the file does not is the same failure as a page
    boundary the file does not support; this feature's notes exist to refuse
    exactly that.

    Two sections, byte-identical geometry, and the sentence that survives is
    the one the counter really does support.
    """
    same = _paragraph("one") + f"<w:p><w:pPr>{_sect(_LETTER)}</w:pPr></w:p>" + _paragraph("two") + _sect(_LETTER)
    differs = (
        _paragraph("one")
        + f"<w:p><w:pPr>{_sect(_LETTER)}</w:pPr></w:p>"
        + _paragraph("two")
        + _sect('w:w="16838" w:h="11906"')
    )

    unchanged = office.preview(_docx(tmp_path / "same.docx", same))
    changed = office.preview(_docx(tmp_path / "differs.docx", differs))

    assert not any("changes its page setup" in note for note in unchanged.notes)
    assert "This file is divided into several sections; every page below uses the first one's page setup." in (
        unchanged.notes
    )
    assert "This file changes its page setup part-way through; every page below uses the first one." in changed.notes
    # Both are laid out on section 1's paper, which is what both sentences say.
    assert unchanged.page_class == changed.page_class == "office-pg-letter office-pmv-4 office-pmh-4"


def test_which_documents_reach_their_own_page_setup_does_not_depend_on_a_read_boundary(tmp_path):
    r"""A cap deciding a paper size is the thing first-wins exists to prevent,
    and for one round it still happened -- keyed on compression rather than on
    block count.

    `_MAX_BLOCKS` was tested once per 64 KiB chunk, so a document that hit the
    cap mid-chunk went on draining the REST of that chunk, and a short-but-
    capped document could reach the body-level `<w:sectPr>` at the end of the
    part while a longer one could not. Measured, two 450-paragraph documents
    that both declare A4 and both truncate to 400 blocks: 17,225 bytes of
    `word/document.xml` gave `office-pg-a4 office-pmv-4 office-pmh-4`, and
    332,225 bytes gave `""`. Same rule, same cap, different paper, because of
    where a read boundary fell.

    The pair is the test, not one long document -- a single fixture passes on
    whichever side of the boundary it happens to sit, which is how the
    property was got wrong.
    """
    sources = [
        _docx(
            tmp_path / f"trunc-{pad}.docx",
            "".join(_paragraph(f"p{n} " + "x" * pad) for n in range(office._MAX_BLOCKS + 50))
            + _sect('w:w="11906" w:h="16838"'),
        )
        for pad in (0, 700)
    ]

    previews = [office.preview(source) for source in sources]

    for preview, source in zip(previews, sources, strict=True):
        with zipfile.ZipFile(source) as archive:
            part = len(archive.read("word/document.xml"))
        assert any("only the beginning is shown" in note for note in preview.notes), part
        # Truncated before the parser reaches the body-level `<w:sectPr>`, so
        # the sheet is this preview's own -- and it says so.
        assert preview.page_class == "", f"{part} bytes of document.xml reached a page setup {part} bytes did not"
        assert (
            "The page size and margins are this preview's own; the file's own page setup could not be shown."
            in preview.paper_notes
        )


def test_a_paragraph_costs_the_characters_it_shows_and_not_the_characters_it_has(tmp_path):
    r"""Round nine, and the same bug class in the same shape as round eight:
    the budget's unit is not the output's unit.

    `_MAX_TEXT` clips a RUN. `_MAX_BLOCKS` counts PARAGRAPHS. Nothing counted
    the characters a paragraph puts on paper, so a `.docx` of three paragraphs
    was under every cap this module had while reaching the template as ~1.1M
    characters -- measured, a **5,914-byte** attachment rendering a 411,896px
    sheet, 478 pages of continuous paper, with `notes` reporting the document
    shown whole because 3 < 400.

    That was already wrong before anything drew a page boundary. It matters
    more now because the client-side paginator's cost is driven by pages and
    lines rather than by blocks -- so this is the SERVER half of the bound the
    paginator's own page ceiling is the client half of.

    Asserted in characters (the unit the fragment emits) and in allocated
    bytes, so it fails rather than hangs.
    """
    body = ("<w:p>" + f"<w:r><w:t>{_LONG_RUN}</w:t></w:r>" * 700 + "</w:p>") * 3
    source = _docx(tmp_path / "huge.docx", body)
    assert source.stat().st_size < 20_000, "the point is that this is a small file"

    preview = None

    def read():
        nonlocal preview
        preview = office.preview(source)

    peak = _peak_bytes(read)
    fragment = _assert_document_invariant(preview)

    for block in preview.blocks:
        characters = sum(len(run.text) for run in block.runs)
        assert characters <= office._MAX_PARAGRAPH_TEXT + office._MAX_TEXT + 1, characters
    assert len(fragment) < 5 * len(preview.blocks) * office._MAX_PARAGRAPH_TEXT
    assert peak <= _DOCUMENT_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"
    # And the truncation is VISIBLE, the same way `_clip()`'s is: a cut a
    # reader cannot see is the failure this module's notes policy refuses.
    assert preview.blocks[0].runs[-1].text == "…"


def test_no_page_boundary_exists_in_anything_the_server_sends(tmp_path):
    r"""The whole of the degraded story, asserted from both ends.

    Every paged rule hangs off `.office-paged`, a class only `paginate()` sets,
    and `.office-sheet`, an element only `paginate()` creates. So with the
    script dead, thrown, or refusing -- a document over the page ceiling, a
    window too narrow to hold the paper -- not one of those rules matches and
    the reader gets the continuous sheet this feature shipped last round,
    outline and notes intact. That is the same rule `office_sheets` follows by
    shipping every pane visible: the un-scripted state is the complete one.
    """
    macros = (_TEMPLATES / "_macros.html").read_text(encoding="utf-8")
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")
    script = (_TEMPLATES / "js" / "office_preview.js").read_text(encoding="utf-8")
    source = _docx(tmp_path / "flat.docx", _paragraph("h", style="Heading1") + _paragraph("body"))

    fragment = _fragment(office.preview(source))

    # `office-sheet-flow`/`office-sheet-num` and not the bare `office-sheet`,
    # which is a substring of the SPREADSHEET pane's `office-sheet-name`.
    for marker in ("office-sheet-flow", "office-sheet-num", "office-paged"):
        assert marker not in macros, f"the macro emits {marker}; then a dead script leaves it half-styled"
        assert marker not in fragment
        assert marker in office_css and marker in script
    # And the un-scripted note is the one that is true of the un-scripted page.
    assert "Pages are not shown here: this is one continuous sheet." in fragment


def test_the_paginator_refuses_before_it_measures_a_single_line():
    r"""The bound in front of the work, one more time, on the client.

    `_MAX_BLOCKS` bounds BLOCKS; this paginator's cost is driven by PAGES and
    LINES, which the file controls and no server cap counts. A document of
    three paragraphs can be hundreds of pages (office.py's
    `_MAX_PARAGRAPH_TEXT` is the server half of this bound), and planning cuts
    across them is real main-thread time on an unauthenticated GET's response.

    One `getBoundingClientRect()` on the continuous article decides it -- and
    it has to come BEFORE the read loop, before `unitsOf`, and before anything
    is written, or the bound is paid for rather than applied. Asserted by
    SOURCE ORDER, which is the only thing a Python test can see and is exactly
    the property that was got wrong the first time.
    """
    script = (_TEMPLATES / "js" / "office_preview.js").read_text(encoding="utf-8")
    code = re.sub(r"//[^\n]*", "", script)
    body = code[code.index("function paginate(") :]

    ceiling = body.index("MAX_PAGES")

    assert ceiling < body.index("unitsOf("), "lines are measured before the page ceiling is checked"
    assert ceiling < body.index("tops.push("), "every block is measured before the page ceiling is checked"
    assert ceiling < body.index('classList.add("office-paged")'), "the DOM is written before the ceiling is checked"
    # The same rule for the width refusal: measuring at one width and laying
    # out at another put four of seven pages over their own paper.
    assert body.index("paperBox(") < ceiling
    assert "refuse(" in body, "a refused mode that says nothing leaves the reader with no idea one was refused"


def _paginate_body() -> str:
    """`paginate()`'s source with the comments stripped, split at its two
    phases. Source order is the only thing a Python test can see of this
    function, and it is exactly the property three of these bugs were."""
    script = (_TEMPLATES / "js" / "office_preview.js").read_text(encoding="utf-8")
    code = re.sub(r"//[^\n]*", "", script)
    return code[code.index("function paginate(") :]


def test_a_sheet_no_block_was_put_on_is_never_drawn_and_never_counted():
    r""" "Preview page N of M" is a number on screen, so M has to be the number
    of sheets a reader can actually see.

    A block that cannot be cut -- one `<li>`, one heading, one enormous table
    row -- stays whole and its sheet GROWS (`.office-sheet-tall`). The packer
    also ran the page counter forward across the pages that block would have
    spanned, and `flowFor()` then created an empty sheet for every number that
    was skipped: measured in Chromium, a three-block document whose middle
    block is one long `<li>` produced 11 sheets, flow heights
    [0, 8556, 0, 0, 0, 0, 0, 0, 0, 0, 28], NINE of them empty, with blank
    paper captioned "Preview page 4 of 11". The honest count is 3.

    Two assertions because there are two halves: the arithmetic does not skip
    pages any more, and a childless sheet is dropped before anything is
    labelled -- the same "prevent it, then also refuse to count it" shape the
    tall sweep already has for the opposite failure.

    The first half asserts what the fix IS, not that one old spelling is
    absent. `"while (cur > H)" not in packing` is satisfied by deleting the
    clamp as well as by fixing it, so it could not tell the fixed code from
    the unfixed -- and an unclamped counter still feeds `page + 1 > MAX_PAGES`,
    so it can refuse pagination on a document well under the ceiling.
    """
    body = _paginate_body()
    split = body.index("var flows = [];")
    packing = body[body.index("for (i = 0; i < kids.length; i++)") : split]
    write = body[split:]

    assert re.search(r"if \(cur > H\)\s*cur = H;", packing), "an overflowing block still runs the page counter on"
    assert "while (cur > H)" not in packing, "the counter still charges pages to a sheet that grew instead"
    assert "children.length" in write, "nothing checks whether a sheet was given anything to hold"
    assert write.index("children.length") < write.index("labelSheets("), "blank sheets are counted before being dropped"


def test_the_page_ceiling_bounds_the_pages_that_are_packed_and_not_only_the_estimate():
    r"""`MAX_PAGES` is called the page ceiling in this file and in SPEC.md, and
    for one round it bounded a number the packer routinely exceeded.

    The pre-flight `estimate` is `articleH / H`, which assumes perfect packing
    -- while every block that cannot be cut wastes the rest of its page. It is
    therefore a LOWER BOUND on the pages, and a correct bound on the WORK,
    which is why it stays: measured, 400 one-row tables each just over half a
    page tall estimated 212 (accepted) and then packed 400 sheets, labelled
    "Preview page 400 of 400" for a document the ceiling exists to refuse past
    300.

    So the same number is applied twice: once in front of the work, and once
    to the pages the packer actually produced -- still before a node is moved,
    so the refusal is the ordinary fallback to the continuous sheet.
    """
    body = _paginate_body()
    split = body.index("var flows = [];")

    packed = [match.start() for match in re.finditer(r"page \+ 1 > MAX_PAGES", body)]

    assert packed, "the ceiling is still applied to the estimate alone"
    assert body.index("estimate > MAX_PAGES") < packed[0], "the cheap early exit must come first"
    assert max(packed) < split, "the ceiling must be decided before anything is written"
    assert "refuse(root, TOO_LONG)" in body, "a refusal that says nothing leaves the reader with no idea one happened"


def test_a_throw_while_the_pages_are_being_cut_puts_the_document_back():
    r"""The half-cut state is worse than either state it sits between, and it
    was reachable.

    `office-paged` went on at the TOP of the write phase and the notes were
    swapped at the BOTTOM, so a throw in between left drawn, UNLABELLED page
    boundaries under "Pages are not shown here: this is one continuous sheet."
    Reproduced by making one `appendChild` throw: 9 `.office-sheet` elements,
    0 `.office-sheet-num` labels, the flat note still on screen -- and
    `schedulePagination`'s catch, whose comment claimed this could not happen,
    performs no rollback and cannot, since by the time it runs the DOM has
    already been rewritten.

    The transition is atomic instead: the class goes on only once every cut
    and every move has worked, and the write phase's own catch puts every
    block back, deletes its sheets and drops the class before re-raising.
    """
    body = _paginate_body()

    paged = body.index('classList.add("office-paged")')

    assert body.index("var flows = [];") < paged, "the class is set before the sheets it describes exist"
    assert body.index("try {") < paged, "the class is set outside the block that can undo it"
    assert body.index("cutText(") < paged, "the class is set before the cuts that can throw"
    assert paged < body.index("labelSheets(") < body.index("notePaged(")
    assert 'classList.remove("office-paged")' in body, "nothing takes the class off again"
    rollback = body[body.index("catch (error)") :]
    assert "undo();" in rollback and "throw error;" in rollback, rollback


def test_a_page_label_cannot_be_read_without_the_word_preview():
    r""" "Page 8 of 37" is a claim about the document. "Preview page 8 of 37" is
    a claim about this rendering, and it is the true one.

    The qualifier travels IN THE SAME PHRASE as the number, on every sheet,
    because a note at the foot of a 37-page scroll is not read by someone who
    scrolled to page 8 -- and an unlabelled boundary is precisely the invented
    fact the note this round replaced was refusing. `M` is honest for the same
    reason the boundaries are: it is the number of sheets this browser just
    laid out, exact by construction, not the file's own claim. (Word's own
    count IS in `docProps/app.xml` and is deliberately never shown: both vault
    files say `<Pages>1</Pages>` for documents of 21 and 342 blocks.)
    """
    script = (_TEMPLATES / "js" / "office_preview.js").read_text(encoding="utf-8")

    label = script[script.index("function labelSheets(") : script.index("function paperBox(")]

    assert '"Preview page "' in label
    assert '" of "' in label
    assert "app.xml" not in script, "Word's own cached page count is not a number this preview may show"
    # And it is a caption on the sheet, not a word in the document. Without
    # `user-select: none` a selection dragged across a boundary takes the
    # label with it: measured on the paginated vault report,
    # `article.textContent` reads "...이어진다.Preview page 2 of 122-1문장이...",
    # the label spliced between the last word of one sheet and the first of the
    # next -- concrete enough that it broke a paged-vs-continuous text diff.
    # Deliberately NOT `aria-hidden`: this qualifier is exactly what a screen
    # reader needs to hear at a boundary, so it stays in the accessibility
    # tree and leaves the clipboard alone.
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")
    caption = office_css[office_css.index(".office-sheet-num {") :].split("}")[0]
    assert "user-select: none" in caption, caption
    assert "aria-hidden" not in script


def _media_blocks(css: str) -> list[tuple[str, str]]:
    """`[(query, body)]` for every `@media` block in a stylesheet, one nesting
    level deep -- enough for this file, which has no nested at-rules."""
    return [
        (match.group(1).strip(), match.group(2))
        for match in re.finditer(r"@media\s*([^{]+)\{((?:[^{}]|\{[^{}]*\})*)\}", css)
    ]


def test_every_state_this_fragment_can_be_in_agrees_about_the_paper(tmp_path):
    r"""Five states, and the sentence about the paper has to be true in each.

    They are: PAGED (the script laid pages out), FLAT (it has not yet, or
    never will), FALLBACK (no page setup this preview has a sheet for),
    TOO NARROW (the phone breakpoint squeezes the paper), and SCRIPT DIED
    part-way (which `paginate()` rolls back into FLAT). "The page size is the
    file's own; its margins are shown to the nearest quarter inch." shipped
    from the server in ALL of them for one round, and in TOO NARROW it is
    false -- measured at a 390px viewport, a 390px-wide sheet with 22.4px
    padding, under that sentence, with `refuse()`'s correction sitting in the
    same list CONTRADICTING it, and with no correction at all if the script
    was dead.

    So the claim ships as a pair and the swap is a MEDIA QUERY, one per
    squeeze and each at the same query as the squeeze it is about -- not a
    script, because a reader whose script never ran is in exactly these two
    states as well.

    **FALLBACK and TOO NARROW are not disjoint, and this test asserted that
    they were.** It required `fallback.paper_notes == [] and
    fallback.squeezed_notes == []` under a docstring arguing that "this
    preview's own sheet is this preview's own at every width, and one sentence
    is the whole truth" -- so the fix was not merely missing, it was forbidden.
    A fallback page carries `office-page` and no `office-pg-*`, which is
    exactly what `office.css`'s `.office-page:not(.office-pg-a5)` matches: it
    is squeezed at <= 40rem like any other, `--page-squeeze: 1.4rem` against a
    `--page-w` still 51rem and a `--page-mh`/`--page-mv` still 6rem. So the one
    state where this preview cannot show the file's geometry was the one state
    where it misstated its OWN, and `refuse()`'s "reopen the preview in a wider
    window" landed in the same list contradicting it. The set-comparison clause
    below cannot see this either -- both @media blocks mention `--page-squeeze`
    AND `.office-note-paper`, so the sets match while a whole class of page
    has no `.office-note-paper` element to swap.

    What this test can see is the CSS and the fragment. The PAGED state it
    names is a live-DOM fact -- `.office-paged` is a class only `paginate()`
    sets -- and its guard is
    `tests/test_wiki_views.py::test_the_office_paper_note_pair_cannot_swap_in_the_paged_state`.
    """
    read = office.preview(_docx(tmp_path / "paper.docx", _paragraph("body") + _sect(_LETTER)))
    fallback = office.preview(_docx(tmp_path / "nopaper.docx", _paragraph("body") + _sect('w:w="10000" w:h="13000"')))
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")
    script = re.sub(r"//[^\n]*", "", (_TEMPLATES / "js" / "office_preview.js").read_text(encoding="utf-8"))

    assert read.paper_notes and read.squeezed_notes, "the geometry claim is unconditional again"
    assert not any("page size" in note for note in read.notes), read.notes
    assert fallback.paper_notes and fallback.squeezed_notes, "the fallback claim is unconditional again"
    assert not any("page size" in note for note in fallback.notes), fallback.notes
    assert (
        "The page size and margins are this preview's own; the file's own page setup could not be shown."
        in fallback.paper_notes
    )
    # And the squeezed half claims neither geometry: not the file's, which was
    # not read, and not this preview's 816px/96px, which is not what is drawn.
    (squeezed,) = fallback.squeezed_notes
    assert "could not be shown" in squeezed and "shown at the window's width" in squeezed
    assert "51rem" not in squeezed
    # The flat/paged pair is untouched by any of this and still says what it said.
    for preview in (read, fallback):
        assert preview.flat_notes == ["Pages are not shown here: this is one continuous sheet."]
        assert any("this preview's pages" in note for note in preview.paged_notes)

    fragment = _fragment(read)

    assert '<li class="office-note-paper">' in fragment
    assert '<li class="office-note-squeezed">' in fragment
    # NOT `hidden`: `hidden` is what the script toggles, and neither of these
    # two may depend on a script having run.
    assert '<li class="office-note-paper" hidden' not in fragment
    assert '<li class="office-note-squeezed" hidden' not in fragment
    assert "office-note-paper" not in script and "office-note-squeezed" not in script
    # And the FALLBACK fragment carries the same two elements, which is what
    # gives the media query something to swap in the state that had nothing.
    fallback_fragment = _fragment(fallback)
    assert '<li class="office-note-paper">' in fallback_fragment
    assert '<li class="office-note-squeezed">' in fallback_fragment

    # ONE QUERY PER SQUEEZE, and the swap at that same query, and if the two
    # sets ever differ there is a band of window widths where the sheet and
    # the sentence disagree. There are two queries now, not one breakpoint:
    # 40rem for the nine papers wider than it and 34.9375rem for A5, which is
    # narrower than the phone breakpoint and needs a squeeze of its own. This
    # is asserted as SETS rather than as a count for that reason.
    squeezes = {query for query, block in _media_blocks(office_css) if "--page-squeeze" in block}
    swaps = {query for query, block in _media_blocks(office_css) if ".office-note-paper" in block}
    assert squeezes and squeezes == swaps, f"the paper is squeezed at {squeezes} and the note swaps at {swaps}"
    # The default has to be declared AFTER every other note rule, or a later
    # `display` beats it and both sentences show at once.
    assert office_css.index(".office-note-squeezed { display: none; }") > office_css.index(
        ".office-preview-notes li[hidden]"
    )
    # And the refusal the script appends in that state does not restate the
    # size claim the fragment is already making correctly -- two sentences
    # about one fact is how the contradiction got on screen in the first place.
    assert "page size" not in script


def test_the_sheet_is_laid_out_on_the_paper_it_was_measured_on():
    r"""Measure where you lay out, or the packer is wrong by construction.

    The continuous sheet and the paged sheet both take their width from
    `--page-w` and their padding from `--page-mv`/`--page-mh`, so the content
    box the blocks were measured in is the content box they are moved into.
    Measured with a harness that got this wrong (one global `box-sizing` short)
    four of seven pages overflowed their own paper by up to 133px.

    BOTH sheets are a FIXED `width`, not a `max-width`, and that is the half of
    this test that was wrong. With `max-width` the measure shrinks with the
    dialog: the same document paginates to 85, 96 or 281 pages at panel widths
    of 1400, 1000 and 700px, and a page holding 154px of text is not a page.
    The continuous sheet was still a `max-width` for one round, which made
    `paginate()`'s "measure where you lay out" check fail across a whole band
    of window widths -- 940-980px paged, 1000-1160px continuous, 1180px+ paged
    again, so WIDENING the window from 980 to 1000 lost the pages.

    And a fixed `width` is only fixed if nothing overrides it. This test used
    to grep `width: var(--page-w)` out of the sheet's own rule and stop, which
    a CASCADE DEFEAT walks straight past: `.office-page > * { max-width: 100% }`
    was written for the continuous sheet's blocks and also matched every
    `.office-sheet`, so narrowing to 700px re-flowed the paper to 594px and ran
    five sheets past their own bottom edge by up to 246px. So the rule that can
    reach a sheet is asserted to be SCOPED, not just to exist.
    """
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")
    script = (_TEMPLATES / "js" / "office_preview.js").read_text(encoding="utf-8")
    page = office_css[office_css.index(".office-page {") :].split("}")[0]
    sheet = office_css[office_css.index(".office-sheet {") :].split("}")[0]

    assert "width: var(--page-w)" in page and "max-width: none" in page
    assert "var(--page-mv)" in page and "var(--page-mh)" in page
    assert "width: var(--page-w)" in sheet and "height: var(--page-h)" in sheet
    assert "padding: var(--page-mv) var(--page-mh)" in sheet
    # No rule may hand a `max-width` to a `.office-page` CHILD without saying
    # which state it is for -- in the paged state those children are the
    # sheets. `:not(.office-paged)` (or an explicit `.office-sheet` exemption)
    # is what keeps the sheet the width it was measured at.
    for rule in re.findall(r"([^{}]*\.office-page\s*>\s*\*[^{}]*)\{([^{}]*)\}", office_css):
        if "max-width" in rule[1]:
            assert ":not(.office-paged)" in rule[0] or ".office-sheet" in rule[0], rule
    # And the desk is what absorbs a window narrower than the paper, in both
    # states, instead of the paper absorbing it.
    desk = office_css[office_css.index(".office-desk {") :].split("}")[0]
    assert "overflow-x: auto" in desk
    # A unit that could not be cut grows its sheet rather than spilling onto
    # the desk or being clipped.
    assert ".office-sheet.office-sheet-tall { height: auto; min-height: var(--page-h); }" in office_css
    assert "paper.width" in script, "the paginator must compare the measured width against the paper's"
    # PRINT USED TO BE PINNED SHUT HERE, and the pin is gone. This test
    # asserted `"@media print" not in office_css` and `"PRINT: NOT DONE" in
    # office_css` on the strength of a measurement that a `<dialog>` opened
    # with `showModal()` is in the top layer, which Chromium would not
    # fragment into the print flow, making every rule in a print block for
    # this fragment unreachable. That was true when it was taken and false by
    # Chromium 151.0.7922.34, re-measured 2026-08-28: the dialog is painted
    # over the article on every printed page, and one print rule setting
    # `display: none` on `dialog.office-preview-dialog[open]` reaches it and
    # gives the reader the article back. The rule landed in the same commit
    # that removed those two assertions;
    # `test_the_preview_dialog_is_not_painted_onto_a_printed_page` below is
    # what guards it now, and `office.css`'s own PRINT block carries the
    # numbers. What survives here is only that those numbers cannot be
    # dropped from the stylesheet unannounced.
    assert "RE-MEASURED 2026-08-28" in office_css, "the retired measurement must not come back unannounced"


def test_the_preview_dialog_is_not_painted_onto_a_printed_page():
    """A modal `<dialog>` DOES print, on every page, and one rule stops it.

    Measured 2026-08-28 on Chromium 151.0.7922.34 (Playwright, 1600x1000,
    `page.pdf(format="Letter")`) against a wiki page of 400 marked lines
    carrying a `.docx` of 120 marked paragraphs that paginates to 15 preview
    sheets. With the rule removed: dialog closed, 161,140 bytes / 17 pages /
    22,161 characters and the document's marker word 0 times; dialog open,
    1,767,111 bytes / 17 pages / 53,311 characters, that word 136 times -- 8
    on every one of the 17 pages -- plus the Download button on all 17 and the
    Close button on page 1. The article printed identically either way, so it
    is an overprint, not a replacement. With the rule: 161,117 bytes / 17
    pages / 22,161 characters, the marker word and both buttons 0 times.

    BOTH HALVES OF THE SELECTOR ARE LOAD-BEARING, which is why this test
    asserts placement and not just presence. `[open]` ties the specificity of
    `dialog.office-preview-dialog[open] { display: flex }` and coming after it
    wins the tie by order; drop either and the dialog computes `display: flex`
    in print media and prints in full (measured one at a time -- 1,767,111
    bytes back both times). A cascade defeat is the failure mode this file
    already records for `max-width` on `.office-page > *`, so the last rule in
    this stylesheet that sets `display` on the dialog has to be this one.
    """
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")
    opens = office_css.index("dialog.office-preview-dialog[open] { display: flex")
    blocks = [
        match
        for match in re.finditer(r"@media\s*([^{]+)\{((?:[^{}]|\{[^{}]*\})*)\}", office_css)
        if match.group(1).strip() == "print"
    ]
    hides = [
        match
        for match in blocks
        if re.search(
            r"dialog\.office-preview-dialog\[open\][^{}]*\{[^{}]*display:\s*none",
            match.group(2),
        )
    ]
    assert hides, "no print-media rule hides the OPEN preview dialog"
    # ORDER: the print block has to come after the rule it is tying with.
    assert hides[0].start() > opens, "the print rule is before the `display: flex` rule and loses the tie by order"
    # And nothing AFTER it may set `display` on the dialog again -- the same
    # cascade defeat `.office-page > *` is scoped against, one selector along.
    for match in re.finditer(r"([^{}]*dialog\.office-preview-dialog[^{}]*)\{([^{}]*)\}", office_css):
        if "display:" in match.group(2) and match.start() >= hides[-1].end():
            raise AssertionError(f"a later rule sets `display` on the dialog: {match.group(0).strip()}")


def test_the_paper_declares_its_own_long_token_wrapping():
    """`.office-page` is an `<article>`, so `wiki.css`'s
    `article { overflow-wrap: anywhere }` was reaching it -- by the tag the
    macro happened to pick, from a stylesheet the Office rules have now left.
    The measure is 624px and a 120-character URL in a Word paragraph is
    ~960px, so the difference is text spilling past the sheet's visible border
    onto the desk.

    Pinned the same way `table.office-table { display: table }` is: where a
    global rule is load-bearing for this fragment, `office.css` restates it
    rather than depending on a tag name in another file.
    """
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")
    paper = office_css[office_css.index(".office-page {") :].split("}")[0]

    assert "overflow-wrap" in paper, paper


def test_every_office_macro_comment_names_the_stylesheet_that_holds_the_rule():
    """A comment pointing at the wrong file is this repo's kind of bug: the
    whole value of "see wiki.css" is that the next reader finds the rule there.
    Moving the Office block into `office.css` made two of them false --
    `office_grid`'s `position: sticky` pointer and `office_runs`'
    `white-space: pre-wrap` pointer.

    Enforced rather than corrected once: inside the `office_*` macros, a
    mention of `wiki.css` is allowed only on a line that also names
    `.wiki-embed-missing`, which is the one rule those macros reference that
    really did stay behind.

    Reads `templating._CSS` rather than `_TEMPLATES / "wiki.css"` since round
    56: that file lives at `moziwiki/static/wiki.css` now (`base.html` links
    it instead of inlining it), and `templating` is where its one canonical
    path is spelled -- a second hard-coded path here is what just broke.
    """
    macros = (_TEMPLATES / "_macros.html").read_text(encoding="utf-8")
    wiki_css = templating._CSS
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")
    office_region = macros[macros.index("{% macro office_notes") :]

    stray = [line.strip() for line in office_region.splitlines() if "wiki.css" in line and "embed-missing" not in line]

    assert stray == [], stray
    # And the rules those comments used to point at really are next door now:
    # NO `office-` selector is left in the global sheet at all, which is the
    # same property `test_a_page_without_an_office_attachment_does_not_ship_
    # the_office_stylesheet` asserts from the served page's side.
    assert "office-" not in wiki_css, "an Office rule is still in the sheet every page links"
    assert ".office-rownum" in office_css and "position: sticky" in office_css
    assert "white-space: pre-wrap" in office_css
    assert ".wiki-embed-missing" in wiki_css


def test_the_outline_reopens_when_the_viewport_stops_being_narrow():
    """`initDoc` wrote `box.open = false` once, at fragment-load time, from the
    viewport as it was then. A reader who opened the preview narrow and then
    widened the window was left with a 240px outline column holding a 63px
    collapsed summary (measured in the browser: `gridCols: "240px 958px"`,
    `detailsOpen: false`) -- the column of dead space the CSS comment and
    `test_a_document_with_one_heading_gets_no_outline_column` both argue
    against, reached from the other side.

    Two properties, and the second is why this is not a one-line change: the
    listener is registered ONCE at module scope, not inside `initDoc`, because
    `initDoc` runs for every attachment the reader opens and a MediaQueryList
    lives on `window` -- a per-fragment listener would keep every discarded
    `<details>` reachable and would fire on all of them.
    """
    script = (_TEMPLATES / "js" / "office_preview.js").read_text(encoding="utf-8")
    code = re.sub(r"//[^\n]*", "", script)
    body = code[code.index("function initDoc(") :]

    # On the MEDIA QUERY, not just anywhere. `addEventListener("change"` on
    # its own is satisfied by `initGrid`'s sheet-tab radio group -- an
    # unrelated feature that has been there since the grid landed -- so this
    # assertion passed with the listener it exists for deleted. The name the
    # `matchMedia()` result is bound to is what ties the two together.
    query = re.search(r"var (\w+) = window\.matchMedia \? window\.matchMedia\(", code)
    assert query, "no MediaQueryList at all; the collapse is a one-shot write again"
    assert re.search(rf"{query.group(1)}\.addEventListener\(\s*\"change\"", code), (
        "nothing listens to the media query; the collapse is still a one-shot write"
    )
    assert code.count("matchMedia(") == 1, "one MediaQueryList, not one per preview opened"
    assert "matchMedia(" not in body[: body.index("\n  }")], "the listener must not be registered inside initDoc"


def test_a_page_without_an_office_attachment_does_not_ship_the_office_stylesheet(client, tmp_path):
    """The chip-and-dialog CSS used to be inlined into every page by
    `base.html`, because it lived in `wiki.css`. It rides the script's gate
    now. Both directions, the same way the script's gate is pinned.

    `wiki.css` itself stopped being inlined in round 56 -- it is served from
    `/static/wiki.css` and linked -- so this gated block is the ONE stylesheet
    this app still puts in a response body, and this test is the only place
    that fact is asserted rather than merely written down. That does not
    change what is checked here: the gate was never about the comparison, it
    is about a page emitting only what it uses.

    The size half of this used to be a bare `> 20_000` under a docstring
    saying "23 KB", and both numbers were written when the stylesheet was the
    chip and the dialog and nothing else. The pageless document rendering,
    the paged sheets and one rule per paper have since taken the gated block
    to 107,880 characters (2026-08-27: 58,926 of stylesheet, 48,423 of script,
    the rest markup), so the bound had four-fifths slack in it -- enough that
    the whole stylesheet could stop shipping and the script alone would still
    clear it.

    So the bound is no longer a number: it is the two files' own lengths, read
    here and inlined verbatim by the template. That cannot rot when either
    file grows, and it says the thing the constant was trying to
    approximate -- ALL of the stylesheet and ALL of the script are behind this
    gate, not merely something bulky."""
    client.put("/pages/plain.md", json={"content": "no attachments here"})
    source = _xlsx(tmp_path / "r.xlsx", [("S", _rows('<row r="1"><c r="A1"><v>1</v></c></row>'))])
    _vault(tmp_path / "wiki", ("r.xlsx", source))
    client.put("/pages/withdoc.md", json={"content": "![[r.xlsx]]"})

    plain = client.get("/wiki/plain.md").text
    embed = client.get("/wiki/withdoc.md").text

    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")
    script = (_TEMPLATES / "js" / "office_preview.js").read_text(encoding="utf-8")

    assert ".office-preview-body" not in plain
    assert ".office-preview-body" in embed
    assert office_css in embed and office_css not in plain
    assert script in embed and script not in plain
    assert len(embed) - len(plain) > len(office_css) + len(script)


# -- the document surface: light in both themes --------------------------------
#
# The preview renders NONE of the file's own colours, so every background on
# screen is this app's substitution and the only question a substitution can be
# judged by is `office.py`'s own: closer to what the file says, or further? A
# `.docx` page and an `.xlsx` cell are white, so the paper is white in BOTH
# themes and the chrome around it is not. The three tests below are the three
# ways that can silently stop being true.

#: Every colour-bearing declaration on the light-locked surface, as
#: `selector -> {property: token}`. The point is the TOKEN: a `var(--ink)` here
#: is #171717 in light and #EDEDED in dark, and #EDEDED on white paper is
#: 1.17:1 -- text that is simply not on the page. Enumerated rather than
#: pattern-matched because the failure has no symptom in light mode at all, and
#: this file's tests run in neither.
_LIGHT_LOCKED = {
    ".office-page {": {"background": "--paper", "color": "--paper-ink", "border": "--paper-rule"},
    ".office-sheet {": {"background": "--paper", "color": "--paper-ink", "border": "--paper-rule"},
    ".office-page .office-h {": {"color": "--paper-ink"},
    ".office-page .office-h5 {": {"color": "--paper-ink-dim"},
    ".office-page .office-h6 {": {"color": "--paper-ink-dim"},
    ".office-page .office-subtitle {": {"color": "--paper-ink-dim", "border-bottom": "--paper-rule"},
    ".office-page .office-quote {": {"color": "--paper-ink-dim", "border-left": "--paper-rule"},
    ".office-page .office-list li::marker {": {"color": "--paper-ink-dim"},
    ".office-sheet-num {": {"color": "--paper-ink-dim"},
    # ALL FOUR SIDES, on both of the tables `wiki.css`'s `th, td { border: 1px
    # solid var(--rule) }` reaches. Asking only about `border-right`/
    # `border-bottom` is what shipped the first leak: `_SETS_PROPERTY` maps
    # each of those to the `border` shorthand as well, so the pre-fix spelling
    # `border-right: …; border-bottom: …` satisfied them exactly as the
    # shorthand does -- while `border-top-color`/`border-left-color` went on
    # arriving from `--rule` and drew a 14.89:1 hairline along the top and left
    # of every cell on white paper in dark mode. Naming all four is what makes
    # the two spellings tell each other apart.
    "table.office-table td {": {
        "border-top": "--paper-rule",
        "border-right": "--paper-rule",
        "border-bottom": "--paper-rule",
        "border-left": "--paper-rule",
    },
    ".office-grid-scroll {": {"background": "--paper", "border": "--paper-rule"},
    "table.office-grid td, table.office-grid th {": {
        "background": "--paper",
        "color": "--paper-ink",
        "border-top": "--paper-rule",
        "border-right": "--paper-rule",
        "border-bottom": "--paper-rule",
        "border-left": "--paper-rule",
    },
    "table.office-grid thead th, table.office-grid td.office-corner {": {
        "background": "--paper-raised",
        "color": "--paper-ink-dim",
    },
    "table.office-grid th.office-rownum, table.office-grid td.office-corner {": {
        "background": "--paper-raised",
        "color": "--paper-ink-dim",
    },
    "table.office-grid td.office-cur {": {"outline": "--paper-accent"},
    "table.office-grid th.office-cur-head, table.office-grid td.office-cur-head {": {
        "color": "--paper-accent",
        "background": "--paper",
    },
}

#: The other half, and it is half of the same claim: the paper is only "framed
#: rather than blasting" if the frame still follows `prefers-color-scheme`.
#: Light-locking one of these turns a dark dialog into a lit window.
_STILL_THEMED = {
    "dialog.office-preview-dialog {": {"background": "--bg", "color": "--ink"},
    ".office-preview-head {": {"background": "--bg-raised"},
    ".office-preview-download, .office-preview-close {": {"background": "--bg", "color": "--ink"},
    ".office-readout {": {"background": "--bg-raised"},
    ".office-readout-ref {": {"color": "--ink-dim"},
    ".office-tab > input:checked + span {": {"background": "--bg-raised", "color": "--ink"},
    ".office-outline-box > summary {": {"color": "--ink-dim"},
    ".office-outline-list a {": {"color": "--ink-dim"},
    ".office-sheet-name {": {"color": "--ink-dim"},
    ".office-preview-notes {": {"color": "--ink-dim", "border-top": "--rule"},
}


#: Which declarations can set a given property, longhand first and then every
#: shorthand that subsumes it. Written out because the first version of the
#: guard below matched the property name literally and therefore could not see
#: `border: 1px solid var(--paper-rule)` when it asked about `border-right` --
#: it passed a stylesheet whose cell borders were half themed and half not,
#: which is the exact leak it had been written to catch. The reverse mistake is
#: just as easy: demanding the longhand would reject a shorthand that is
#: correct. So the guard asks what the CASCADE resolves to instead, and this
#: table is what tells it which declarations are in that race.
_SETS_PROPERTY = {
    "background": ("background", "background-color"),
    "color": ("color",),
    "border": ("border", "border-color"),
    "border-top": ("border-top", "border-top-color", "border", "border-color"),
    "border-right": ("border-right", "border-right-color", "border", "border-color"),
    "border-bottom": ("border-bottom", "border-bottom-color", "border", "border-color"),
    "border-left": ("border-left", "border-left-color", "border", "border-color"),
    "outline": ("outline", "outline-color"),
}

#: The declaration names that can carry a COLOUR, derived from the table above
#: so the two cannot drift. Used by
#: `test_no_global_rule_colours_anything_on_the_light_locked_surface` to decide
#: which `wiki.css` rules reach the paper: it grepped for `(color|background)`
#: only, so `th, td { border: 1px solid var(--rule) }` -- the rule that
#: produced the leak that test's own comment describes -- never put `td` in the
#: set at all. Each name is matched with `\s*:` immediately after it, which is
#: what keeps `border-collapse` (not a colour) out.
_COLOUR_PROPERTIES = sorted({name for spellings in _SETS_PROPERTY.values() for name in spellings})

#: The elements whose used `color-scheme` decides a colour NO declaration in
#: `office.css` can set: the UA's own selection highlight, and the scrollbars
#: of the two elements on this surface that scroll. Left to `:root`'s `light
#: dark` the paper had a dark-mode highlight on it -- #171717 ink on
#: rgb(101,130,162), 4.50:1, under AA on the one surface state a reader makes
#: by hand. Asserted here because `_SETS_PROPERTY` has no entry for it and
#: cannot: `color-scheme` is not a colour and has no token.
_LIGHT_SCHEMED = (".office-page {", ".office-sheet {", ".office-grid-scroll {")


def _resolves_to(body: str, prop: str, token: str) -> bool:
    """Does `prop` end up as `var(token)` once this rule's own cascade settles?

    Takes the LAST declaration in the rule that sets `prop` -- by any spelling
    `_SETS_PROPERTY` knows -- and asks whether that one names the token. Last
    rather than any, because a later declaration overrides an earlier one, so
    "some declaration mentions the right token" is satisfied by a stylesheet
    that then overrides it with the wrong one.

    Comments come out FIRST, and that is not tidiness. Each declaration is
    anchored on `(?:^|;)`, so a declaration whose preceding non-whitespace
    characters are `*/` was invisible to the scan -- and inter-declaration
    `/* ... */` is the house style of `office.css` (`.office-page` has two of
    them between its own declarations). The failure that produced is exactly
    the one the paragraph above says this function prevents: an earlier
    correct declaration wins the scan while the real cascade resolves to the
    later, wrong one.
    """
    body = re.sub(r"/\*.*?\*/", " ", body, flags=re.S)
    spellings = _SETS_PROPERTY.get(prop, (prop,))
    pattern = re.compile(
        rf"(?:^|;)\s*(?P<prop>{'|'.join(re.escape(name) for name in spellings)})\s*:(?P<value>[^;]*)",
        re.IGNORECASE,
    )
    winner = None
    for match in pattern.finditer(body):
        winner = match
    return winner is not None and f"var({token})" in winner.group("value")


def _rule_body(css: str, selector: str) -> str:
    """The declarations of the TOP-LEVEL rule with this selector.

    Anchored to the start of a line, which is not fussiness: `.office-page {`
    is a substring of `.office-paged .office-page {` and of the indented
    override inside the phone breakpoint, and grabbing either of those instead
    asserts about a rule that only applies in one state.
    """
    anchor = "\n" + selector
    assert css.count(anchor) == 1, f"{selector!r} opens {css.count(anchor)} top-level rules"
    return css[css.index(anchor) + len(anchor) :].split("}", 1)[0]


def test_the_document_surface_is_light_in_both_themes_and_its_frame_is_not(tmp_path):
    r"""The paper does not flip and the chrome does, asserted as two lists.

    This file used to say the opposite, in a comment headed "PAPER IS THE
    LIGHTER OF THE PAIR IN BOTH THEMES", and shipped `--paper: #17171A` under
    `prefers-color-scheme: dark`. The argument that overturned it is the one
    `office.py` uses for every other substitution it makes: this preview draws
    none of the file's own colours, the file's page and cell background is
    white, and substituting dark is a LARGER departure from the file than
    substituting white.

    Light-locking `--paper` alone is not the change and that is why this test
    is a token list rather than a hex check. The ink has to flip with the
    paper: dark mode's `--ink` is #EDEDED, which on white paper is 1.17:1, and
    every rule, border, marker and accent that lands on the sheet is the same
    trap one element at a time.
    """
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")

    for selector, declarations in _LIGHT_LOCKED.items():
        body = _rule_body(office_css, selector)
        for prop, token in declarations.items():
            assert _resolves_to(body, prop, token), (
                f"{selector} {prop} does not resolve to var({token}): {' '.join(body.split())}"
            )
    for selector, declarations in _STILL_THEMED.items():
        body = _rule_body(office_css, selector)
        for prop, token in declarations.items():
            assert _resolves_to(body, prop, token), (
                f"{selector} {prop} no longer follows the theme: {' '.join(body.split())}"
            )

    # The one surface colour no declaration in this file can set, and it was
    # asserted nowhere at all -- `grep -rn "color-scheme" tests/` found only
    # `prefers-color-scheme` matches. See `_LIGHT_SCHEMED`.
    for selector in _LIGHT_SCHEMED:
        body = re.sub(r"/\*.*?\*/", " ", _rule_body(office_css, selector), flags=re.S)
        assert re.search(r"(^|;)\s*color-scheme\s*:\s*light\s*(;|$)", body), (
            f"{selector} does not pin its used colour scheme, so the UA picks the selection highlight"
        )

    # And no `@media (prefers-color-scheme: ...)` block may redefine a surface
    # token. That is the mechanism the old rendering used, so it is the exact
    # thing a revert would reach for.
    for query, block in _media_blocks(office_css):
        if "prefers-color-scheme" not in query:
            continue
        assert not re.search(r"--paper[a-z-]*\s*:", block), f"{query} redefines a paper token: {block.strip()}"
        # `--desk` is the one that still flips, and it must: a themed desk is
        # what frames the light paper instead of letting it blast.
        assert "--desk:" in block, f"{query} no longer themes the desk: {block.strip()}"

    # The whole set is declared once, on the two wrappers that have the surface.
    tokens = _rule_body(office_css, ".office-doc, .office-workbook {")
    for token in ("--paper", "--paper-raised", "--paper-ink", "--paper-ink-dim", "--paper-rule", "--paper-accent"):
        assert f"{token}:" in tokens, f"{token} is not declared on the surface wrappers"
    # --paper-accent aliases --accent-solid rather than --accent, and the
    # guarantee it is aliased FOR is that wiki.css declares it once: --accent's
    # own dark value is 3.64:1 on white, which fails on this surface in dark
    # mode only.
    assert "--paper-accent: var(--accent-solid)" in tokens
    # `templating._CSS`, not a second hard-coded path: the global sheet moved
    # to `moziwiki/static/wiki.css` in round 56 and `templating` owns where it
    # is. The value is byte-identical to what the browser gets -- see
    # `test_the_stylesheet_the_page_links_is_the_stylesheet_this_process_read`,
    # which is the one thread tying this string to the served response.
    wiki_css = templating._CSS
    light, dark = wiki_css.split("@media (prefers-color-scheme: dark)", 1)
    assert re.search(r"--accent-solid:\s*#[0-9A-Fa-f]{6}", light)
    assert "--accent-solid:" not in dark, "--accent-solid gained a dark value; --paper-accent has no fallback"


class _OnTheSurface(HTMLParser):
    """Every tag the fragment puts INSIDE the light-locked surface.

    Scoped, and the scope is the whole point: `wiki.css` colours `a` by name
    too, and this fragment has plenty of them -- in the outline pane, which is
    chrome and is supposed to follow the theme. Only what is inside
    `.office-page` (the Word sheet) or `table.office-grid` (the spreadsheet) is
    on the surface this test is about.
    """

    _ROOTS = ("office-page", "office-grid")
    #: Tags HTMLParser never hands back an end event for, so they cannot be
    #: counted on the open-element stack.
    _VOID = {"br", "hr", "img", "input", "col", "meta", "link"}

    def __init__(self) -> None:
        super().__init__()
        self.found: set[str] = set()
        self._depth = 0
        self._stack: list[bool] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._VOID:
            if self._depth:
                self.found.add(tag)
            return
        classes = dict(attrs).get("class", "") or ""
        opens = any(root in classes.split() for root in self._ROOTS)
        if self._depth:
            self.found.add(tag)
        self._stack.append(opens)
        if opens:
            self._depth += 1

    def handle_endtag(self, tag):
        if tag in self._VOID or not self._stack:
            return
        if self._stack.pop():
            self._depth -= 1

    @classmethod
    def tags(cls, fragment: str) -> set[str]:
        parser = cls()
        parser.feed(fragment)
        assert parser.found, "no surface found in the fragment; the roots moved"
        return parser.found


#: Bare element selectors in `wiki.css` that set a colour AND name a tag this
#: fragment puts on the light-locked surface, each mapped to the `office.css`
#: rule that has to neutralise it. An INHERITED value loses to any rule that
#: matches the element directly, whatever the specificity, so `--paper-ink` on
#: `.office-page` does nothing for a tag wiki.css colours by name.
_GLOBAL_RULES_THAT_REACH_THE_PAPER = {
    # The heading tags are shifted down two, so a Word `Heading 1` is an <h3>
    # and matched `h1, h2, h3 { color: var(--ink) }`: #EDEDED on white paper,
    # 1.17:1, a heading that is not there. It shipped, and a screenshot caught
    # it rather than any number office.css states.
    "h3": (".office-page .office-h {",),
    # `th { background: var(--bg-raised) }` reaches the grid's column-letter
    # header row and its row-number gutter, and `th, td { border: 1px solid
    # var(--rule) }` reaches every cell of both tables on the surface.
    "th": (
        "table.office-grid td, table.office-grid th {",
        "table.office-grid thead th, table.office-grid td.office-corner {",
    ),
    "td": ("table.office-table td {", "table.office-grid td, table.office-grid th {"),
}


def test_no_global_rule_colours_anything_on_the_light_locked_surface(tmp_path):
    r"""The trap that only exists because `office.css` is a SECOND stylesheet.

    `wiki.css` applies to every page, this fragment renders inside it, and a
    bare element selector there beats the paper's inherited colour outright.
    So the set of tags wiki.css colours by name, intersected with the set of
    tags this fragment emits onto the paper, has to be enumerated and each one
    neutralised -- and the test's real job is to FAIL when either set grows.

    Round 56 moved that sheet out of the response (`moziwiki/static/wiki.css`,
    reached by a `<link>` in `base.html`) and NOTHING here changes: a linked
    stylesheet cascades exactly as an inlined one does, so the premise is the
    same sentence with one word swapped. Only the path moved, which is why
    this reads `templating._CSS` rather than spelling one out again.

    Same family as `table { display: block }` and `[hidden]`, both of which
    this file already restates for the same reason; this is the colour one.
    """
    wiki_css = re.sub(r"/\*.*?\*/", "", templating._CSS, flags=re.S)
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")

    # Every property that can carry a COLOUR, not `color|background` alone:
    # the second of the two leaks office.css names was `th, td { border: 1px
    # solid var(--rule) }`, and a scan for those two words never put `td` in
    # this set. `_COLOUR_PROPERTIES` is derived from `_SETS_PROPERTY`, so the
    # guard and the shorthand table cannot drift apart.
    colours = re.compile(rf"(^|;|\s)({'|'.join(_COLOUR_PROPERTIES)})\s*:")
    coloured: set[str] = set()
    for match in re.finditer(r"(?:^|\})\s*([^{}@]+)\{([^{}]*)\}", wiki_css, re.M):
        if not colours.search(match.group(2)):
            continue
        for part in match.group(1).split(","):
            part = part.strip()
            if re.fullmatch(r"[a-z][a-z0-9]*", part):
                coloured.add(part)

    # What the fragment actually puts on the paper and in the grid. Rendered,
    # not guessed: the tag a heading level picks is computed in the macro.
    document = office.preview(
        _docx(
            tmp_path / "surface.docx",
            _paragraph("Title", style="Title")
            + _paragraph("Subtitle", style="Subtitle")
            + "".join(_paragraph(f"h{level}", style=f"Heading{level}") for level in range(1, 7))
            + _paragraph("Quote", style="IntenseQuote")
            + _list_item("bullet")
            + _paragraph("body")
            + "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc></w:tr></w:tbl>",
        )
    )
    workbook = office.preview(
        _xlsx(tmp_path / "surface.xlsx", [("S", _rows('<row r="1"><c r="A1"><v>1</v></c></row>'))])
    )
    emitted = _OnTheSurface.tags(_fragment(document)) | _OnTheSurface.tags(_fragment(workbook))

    reaching = coloured & emitted
    assert reaching == set(_GLOBAL_RULES_THAT_REACH_THE_PAPER), (
        f"wiki.css colours {sorted(reaching)} by tag name and this fragment emits them; "
        f"enumerated: {sorted(_GLOBAL_RULES_THAT_REACH_THE_PAPER)}"
    )
    for tag, selectors in _GLOBAL_RULES_THAT_REACH_THE_PAPER.items():
        for selector in selectors:
            body = _rule_body(office_css, selector)
            assert "var(--paper" in body, (
                f"<{tag}> is coloured by wiki.css and {selector} does not restate a paper token"
            )


# -- round 50 ------------------------------------------------------------------


def test_excels_own_largest_number_under_a_percent_or_elapsed_format_still_previews(tmp_path):
    """`_format_number()`'s finiteness guard ran BEFORE the two multiplications
    that manufacture a fresh infinity.

    The guard's own comment names the exception it exists to stop
    (`_plain_number()`'s `int(value)` raising `OverflowError`) and then two
    branches below build a NEW float: `value * 100` for a percentage and
    `abs(value) * 86400` inside `_elapsed()`. `9.99999999999999E+307` is
    Excel's documented maximum cell value and `numFmtId="9"` is one toolbar
    click, so this was reachable through a workbook Excel itself writes: the
    backstop caught it, the whole workbook -- every other sheet and cell
    included -- was replaced by "This file could not be previewed", and every
    request logged a traceback.
    """
    assert office._format_number("9.99999999999999e307", "percent") == "9.99999999999999e307"
    assert office._format_number("2.1e303", "duration") == "2.1e303"
    # The edge is the ARITHMETIC and not the parse: just under it still converts.
    assert office._format_number("2.08e303", "duration").endswith(":37:04")
    assert office._format_number("0.5", "percent") == "50%"
    assert office._format_number("1.25", "duration") == "30:00:00"

    body = _rows(
        '<row r="1"><c r="A1" s="2"><v>9.99999999999999E+307</v></c>'
        '<c r="B1" t="inlineStr"><is><t>the rest of the sheet</t></is></c></row>'
    )
    preview = office.preview(_xlsx(tmp_path / "huge-percent.xlsx", [("S", body)], styles=_STYLES))

    (row,) = preview.sheets[0].rows
    assert [cell.text for cell in row.cells] == ["9.99999999999999E+307", "the rest of the sheet"]


def test_a_boolean_cell_shows_the_boolean_the_file_stores(tmp_path):
    """`t="b"` with `<v>true</v>` rendered **FALSE** -- the negation of the
    cell's value, not an approximation of it.

    XML Schema's boolean lexical space is `{1, 0, true, false}` and the branch
    recognised one of the two true spellings. The three-way split is what made
    it invisible: the FALSE cells were right and only the TRUE ones were
    wrong, so the column looked plausible.
    """
    shown = {}
    for stored in ("1", "0", "true", "TRUE", "false", "", "X"):
        body = _rows(f'<row r="1"><c r="A1" t="b"><v>{stored}</v></c></row>')
        (row,) = office.preview(_xlsx(tmp_path / "bool.xlsx", [("S", body)])).sheets[0].rows
        shown[stored] = row.cells[0].text

    assert shown == {
        "1": "TRUE",
        "true": "TRUE",
        "TRUE": "TRUE",
        "0": "FALSE",
        "false": "FALSE",
        # Not a boolean at all: blank, which is where every other unreadable
        # value on this path already lands. A confident wrong answer is the one
        # outcome `notes` cannot cover, since no note says booleans may invert.
        "": "",
        "X": "",
    }


def test_every_count_a_workbook_declares_goes_through_a_regex_first(tmp_path):
    """`int(raw)` for a shared-string index and `int(node.get("s"))` for a style
    were the last file-declared counts with no pattern in front of them.

    `_ROW_REF_RE`'s comment states the rule for the whole module -- "a bare
    `int()` is not a bound" -- and `_TWIPS_RE`'s states both consequences.
    Measured against a table of 13 shared strings: `1_0` (PEP 515), `" 10 "`,
    `+10`, `１２` (fullwidth) and `١٢` (Arabic-Indic) each selected a real
    shared string, and none of them is an index in any spreadsheet reader's
    terms.
    """
    shared = [f"SS{index}" for index in range(13)]
    shown = {}
    for stored in ("10", "1_0", " 10 ", "+10", "１２", "١٢", "12345678"):
        body = _rows(f'<row r="1"><c r="A1" t="s"><v>{stored}</v></c></row>')
        source = _xlsx(tmp_path / "index.xlsx", [("S", body)], shared=shared)
        (row,) = office.preview(source).sheets[0].rows
        shown[stored] = row.cells[0].text

    assert shown == {
        "10": "SS10",
        "1_0": "",
        " 10 ": "",
        "+10": "",
        "１２": "",
        "١٢": "",
        # Longer than a reference, refused by the width rather than by `int()`.
        "12345678": "",
    }
    # The `s` attribute takes the same route: a style index that is not digits
    # is no style, and the bold font behind index 3 is not applied.
    body = _rows('<row r="1"><c r="A1" s="+3" t="inlineStr"><is><t>x</t></is></c></row>')
    (row,) = office.preview(_xlsx(tmp_path / "style.xlsx", [("S", body)], styles=_STYLES)).sheets[0].rows
    assert row.cells[0].bold is False


def test_a_cells_reference_decides_its_column_and_the_rows_own_r_decides_its_row(tmp_path):
    """`_read_row()` reads `_CELL_REF_RE`'s letters and nothing else.

    The docstring claimed "every cell lands at its own ADDRESS" and an address
    has two halves; `match.group(2)` is parsed and then discarded by every
    caller on this path. That is deliberate -- the row half of a `<c r>` is
    redundant with the `<row r>` that contains it -- and it is pinned here so
    the claim in the code stays stated per axis.
    """
    body = _rows(
        '<row r="1"><c r="C1" t="inlineStr"><is><t>C</t></is></c><c r="A7" t="inlineStr"><is><t>A</t></is></c></row>'
    )

    (row,) = office.preview(_xlsx(tmp_path / "addr.xlsx", [("S", body)])).sheets[0].rows

    # The column half is honoured -- `A7` goes back to column A, not to D.
    assert [cell.text for cell in row.cells] == ["A", "", "C"]
    # The row half is not read at all: the gutter is the `<row r>`.
    assert row.number == 1


def test_a_table_with_more_cell_paragraphs_than_the_block_cap_is_still_a_table(tmp_path):
    """`pending` held every `<w:p>` a table contains until the `</w:tbl>` that
    claims them, and the block cap counted them.

    So a table with more than `_MAX_BLOCKS` cell paragraphs tripped the cap
    before its own close and the return path hoisted exactly what
    `_drop_inside()` exists to prevent: measured, 51 x 8 in 1,738 bytes came
    out as 400 loose paragraphs in one column, `fragment.count("<table")` == 0,
    `_table_block()` never called -- so `_MAX_TABLE_ROWS`/`_MAX_COLUMNS` never
    bound either -- and the paragraph after the table unread.
    """
    body = (
        _paragraph("INTRO")
        + "<w:tbl>"
        + ("<w:tr>" + "<w:tc><w:p><w:r><w:t>c</w:t></w:r></w:p></w:tc>" * 8 + "</w:tr>") * 51
        + "</w:tbl>"
        + _paragraph("AFTERWORD")
    )

    preview = office.preview(_docx(tmp_path / "real-table.docx", body))

    assert [block.kind for block in preview.blocks] == ["paragraph", "table", "paragraph"]
    assert [run.text for run in preview.blocks[-1].runs] == ["AFTERWORD"]
    assert len(preview.blocks[1].rows) == 51
    assert "<table" in _fragment(preview)
    assert not any("longer than" in note for note in preview.notes)


def test_one_paragraph_in_a_surplus_cell_does_not_turn_the_row_trim_off(tmp_path):
    """`_trim_row()` skipped the free ENTIRELY when any surplus cell held a
    `<w:p>` or a `<w:tbl>`.

    A Word cell ALWAYS holds a `<w:p>` -- it is the required content of
    `CT_Tc`, and both `.docx` files in the vault have one in every cell -- so
    the guard was live only against `<w:tc/>`, the spelling Word never writes
    and the one the fixture above uses. 122 bytes of paragraph in the last cell
    of each row put the peak back to 33,014,550, the number `_trim_row()`'s own
    docstring credits to the unfixed code.
    """
    poisoned = (
        "<w:tbl>"
        + ("<w:tr>" + "<w:tc/>" * 3999 + "<w:tc><w:p><w:r><w:t>z</w:t></w:r></w:p></w:tc></w:tr>")
        * office._MAX_TABLE_ROWS
        + "</w:tbl>"
    )
    source = _docx(tmp_path / "poisoned-wide-table.docx", poisoned)

    preview = None

    def read():
        nonlocal preview
        preview = office.preview(source)

    peak = _peak_bytes(read)

    assert sum(len(row) for row in preview.blocks[0].rows) == office._MAX_TABLE_ROWS * office._MAX_COLUMNS
    assert peak <= _DOCUMENT_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"


@pytest.mark.parametrize(
    ("wrapper", "body"),
    [
        ("a content control", "<w:sdt><w:sdtContent>{inner}</w:sdtContent></w:sdt>"),
        ("a customXml wrapper", "<w:customXml>{inner}</w:customXml>"),
        (
            "a text box",
            '<w:p><w:r><w:pict><v:textbox xmlns:v="urn:schemas-microsoft-com:vml">'
            "<w:txbxContent>{inner}</w:txbxContent></v:textbox></w:pict></w:r></w:p>",
        ),
    ],
)
def test_a_paragraph_one_level_below_a_table_cell_is_still_that_cells_text(tmp_path, wrapper, body):
    """Two functions disagreed about what a `<w:tc>` owns.

    `_drop_inside()` forgets every DESCENDANT `<w:p>` of the closing table on
    the ground that the table "read them myself"; `_cell_pieces()` kept only
    DIRECT children. A paragraph one level deeper was therefore dropped by the
    first and never read by the second -- absent from the fragment, absent from
    `notes`. The wrappers are ordinary cell content, not exotica: every form
    and template built in Word puts a content control in a table cell. The SAME
    wrappers in the body render correctly, which is what made this a
    cell-specific defect rather than a policy.
    """
    inner = "<w:p><w:r><w:t>INNER</w:t></w:r></w:p>"
    cell = "<w:p><w:r><w:t>CELL</w:t></w:r></w:p>" + body.format(inner=inner)
    source = _docx(tmp_path / "wrapped.docx", f"<w:tbl><w:tr><w:tc>{cell}</w:tc></w:tr></w:tbl>")

    preview = office.preview(source)

    (row,) = preview.blocks[0].rows
    assert row[0].text == "CELL\nINNER", f"{wrapper} hid its paragraph from the cell that holds it"


@pytest.mark.parametrize(
    ("shape", "table", "expected"),
    [
        # A cell-level content control. The wrapped cell was skipped inside a
        # row that rendered, so every value after it moved LEFT by one column:
        # the due date arrived under "Owner".
        (
            "a cell in a content control",
            "<w:tbl>"
            "<w:tr><w:tc><w:p><w:r><w:t>Item</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>Owner</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>Due</w:t></w:r></w:p></w:tc></w:tr>"
            "<w:tr><w:tc><w:p><w:r><w:t>Spec</w:t></w:r></w:p></w:tc>"
            "<w:sdt><w:sdtContent><w:tc><w:p><w:r><w:t>Alice</w:t></w:r></w:p></w:tc></w:sdtContent></w:sdt>"
            "<w:tc><w:p><w:r><w:t>2026-09-01</w:t></w:r></w:p></w:tc></w:tr>"
            "</w:tbl>",
            [["Item", "Owner", "Due"], ["Spec", "Alice", "2026-09-01"]],
        ),
        # A Repeating Section content control around a whole ROW. It vanished
        # outright -- `_close_element()`'s `<w:tc>` arm had already claimed its
        # paragraphs, so they were not even hoisted as loose blocks.
        (
            "a row in a content control",
            "<w:tbl>"
            "<w:tr><w:tc><w:p><w:r><w:t>h0</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>h1</w:t></w:r></w:p></w:tc></w:tr>"
            "<w:sdt><w:sdtContent><w:tr>"
            "<w:tc><w:p><w:r><w:t>s0</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>s1</w:t></w:r></w:p></w:tc></w:tr></w:sdtContent></w:sdt>"
            "<w:tr><w:tc><w:p><w:r><w:t>z0</w:t></w:r></w:p></w:tc>"
            "<w:tc><w:p><w:r><w:t>z1</w:t></w:r></w:p></w:tc></w:tr>"
            "</w:tbl>",
            [["h0", "h1"], ["s0", "s1"], ["z0", "z1"]],
        ),
        # `w:customXml` is the other member of `EG_ContentRowContent` /
        # `EG_ContentCellContent`, at both levels at once.
        (
            "a row and a cell in a customXml wrapper",
            "<w:tbl>"
            "<w:customXml><w:tr>"
            "<w:tc><w:p><w:r><w:t>a</w:t></w:r></w:p></w:tc>"
            "<w:customXml><w:tc><w:p><w:r><w:t>b</w:t></w:r></w:p></w:tc></w:customXml>"
            "</w:tr></w:customXml></w:tbl>",
            [["a", "b"]],
        ),
        # And the descent must not cross into a table nested in a cell: those
        # `<w:tr>` elements belong to the inner table, which `_cell_pieces()`
        # flattens into the cell that holds it.
        (
            "a table nested in a cell is not the outer table's rows",
            "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>outer</w:t></w:r></w:p>"
            "<w:tbl><w:tr><w:tc><w:p><w:r><w:t>inner</w:t></w:r></w:p></w:tc></w:tr></w:tbl>"
            "</w:tc></w:tr></w:tbl>",
            [["outer\ninner"]],
        ),
    ],
    ids=["cell in sdt", "row in sdt", "row and cell in customXml", "nested table is not a row"],
)
def test_a_table_row_or_cell_inside_a_content_control_is_still_the_tables_own(tmp_path, shape, table, expected):
    """`_table_block()` read the DIRECT children of `<w:tbl>` for `w:tr` and
    the direct children of `<w:tr>` for `w:tc`. ECMA-376 puts `w:sdt` and
    `w:customXml` in both `EG_ContentRowContent` and `EG_ContentCellContent`,
    and `w:sdt` is what Word writes for a Repeating Section or a cell-level
    content control -- the wrapper `_cell_pieces()`' own comment calls "the
    content control every Word form and template uses", handled one level down
    and nowhere else.

    Neither loss set `rows_cut`/`columns_cut`, so `notes` reported the document
    shown whole while a column had sheared. That is the failure the spreadsheet
    half has an enforced invariant against: `_merge_map()`'s "a cell must never
    vanish under a span that is not visible", after a merge "dropped row 3's
    `A` and shifted `B`/`C` left under the wrong headers, silently".
    """
    source = _docx(tmp_path / "wrapped-table.docx", table)

    preview = office.preview(source)

    assert [[cell.text for cell in row] for row in preview.blocks[0].rows] == expected, shape
    assert not [note for note in preview.notes if "table" in note.lower()], shape


@pytest.mark.parametrize(
    ("shape", "prefix"),
    [
        ("empty rows", "<w:tr/>"),
        ("rows carrying only row properties", '<w:tr><w:trPr><w:trHeight w:val="240"/></w:trPr></w:tr>'),
    ],
)
def test_the_rows_the_row_cap_counts_are_the_rows_the_table_draws(tmp_path, shape, prefix):
    """`_trim_row()`'s row clear counted every `<w:tr>` that CLOSED while
    `_table_block()` appends `if cells:` only, so the budget's unit was not the
    output's -- this module's own named bug class, introduced by the fix that
    reasons about exactly that.

    Fifty cell-less rows in front of a hundred one-cell rows: the fifty spend
    the allowance, the clear then EMPTIES rows the table was going to draw, and
    the note says "A table longer than 100 rows shows its first 100" -- untrue
    in both halves, out of a 969-byte attachment, with the rows destroyed in
    the tree so nothing downstream can recover them.

    100 is `_MAX_TABLE_ROWS`; the fixture is built from the constant so it
    tracks it, and the assertion is that the table is drawn WHOLE -- there is
    nothing here to cut.
    """
    body = (
        "<w:tbl>"
        + prefix * 50
        + "".join(
            f"<w:tr><w:tc><w:p><w:r><w:t>r{index}</w:t></w:r></w:p></w:tc></w:tr>"
            for index in range(office._MAX_TABLE_ROWS)
        )
        + "</w:tbl>"
    )
    source = _docx(tmp_path / "cell-less-rows.docx", body)

    preview = office.preview(source)

    rows = preview.blocks[0].rows
    assert len(rows) == office._MAX_TABLE_ROWS, shape
    assert rows[-1][0].text == f"r{office._MAX_TABLE_ROWS - 1}", shape
    assert not [note for note in preview.notes if "table" in note.lower()], shape


def test_a_table_cell_does_not_read_the_fallback_copy_of_a_text_box(tmp_path):
    """`<mc:AlternateContent>` carries the SAME `<w:txbxContent>` twice.

    The body path drops `<mc:Fallback>` (`_close_element()`); the cell path had
    to learn the same rule the moment it started looking below its direct
    children, or a text box in a cell would render its text twice.
    """
    box = "<w:txbxContent><w:p><w:r><w:t>BOX</w:t></w:r></w:p></w:txbxContent>"
    cell = (
        '<mc:AlternateContent xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006">'
        f"<mc:Choice>{box}</mc:Choice><mc:Fallback>{box}</mc:Fallback></mc:AlternateContent>"
    )
    source = _docx(tmp_path / "alt-cell.docx", f"<w:tbl><w:tr><w:tc>{cell}</w:tc></w:tr></w:tbl>")

    (row,) = office.preview(source).blocks[0].rows

    assert row[0].text == "BOX"


def test_a_table_this_preview_cut_down_says_so(tmp_path):
    """The per-row, per-column and per-depth cuts were the only truncations
    left in this module with no sentence.

    `office.py`'s docstring states the policy three times ("the gaps are *said
    out loud* in `Preview.notes`"), `_stopped_note()` has one sentence per
    reason and the spreadsheet half has carried `Sheet.truncated`/`Sheet.wide`
    for the same cuts since it was written. Measured before this: a 150-row
    table showed 100 rows, a 60-column table showed 40 and eight levels of
    nesting lost four of the file's nine text tokens -- each under the
    unchanged four-sentence baseline.
    """
    long_table = "<w:tbl>" + "<w:tr><w:tc><w:p><w:r><w:t>r</w:t></w:r></w:p></w:tc></w:tr>" * 150 + "</w:tbl>"
    preview = office.preview(_docx(tmp_path / "long.docx", long_table))
    assert len(preview.blocks[0].rows) == office._MAX_TABLE_ROWS
    assert f"A table longer than {office._MAX_TABLE_ROWS} rows shows its first {office._MAX_TABLE_ROWS}." in (
        preview.notes
    )

    wide = "<w:tbl><w:tr>" + "<w:tc><w:p><w:r><w:t>c</w:t></w:r></w:p></w:tc>" * 60 + "</w:tr></w:tbl>"
    preview = office.preview(_docx(tmp_path / "wide.docx", wide))
    assert len(preview.blocks[0].rows[0]) == office._MAX_COLUMNS
    assert f"A table wider than {office._MAX_COLUMNS} columns shows its first {office._MAX_COLUMNS}." in preview.notes

    deep = "<w:p><w:r><w:t>DEEPEST</w:t></w:r></w:p>"
    for level in range(8, 0, -1):
        deep = f"<w:tbl><w:tr><w:tc><w:p><w:r><w:t>L{level}</w:t></w:r></w:p>{deep}</w:tc></w:tr></w:tbl>"
    preview = office.preview(_docx(tmp_path / "deep.docx", deep))
    assert "DEEPEST" not in _fragment(preview)
    assert (
        f"A table nested more than {office._MAX_TABLE_DEPTH} deep inside another table's cell is not read that far."
    ) in preview.notes


def test_how_deeply_a_cell_nests_tables_is_not_the_files_decision():
    """`_MAX_TABLE_DEPTH` was the one cap in `office.py` with ZERO references
    anywhere in `tests/`.

    No test named it, no fixture was built from it, and raising it 4 -> 400
    left the whole suite green while taking a 635-byte `.docx` from 54 ms to
    1,599 ms. `test_tables_nested_one_inside_the_next_still_reach_a_cap` looks
    like it covers this and does not: it builds top-level `<w:tbl>` chains and
    asserts the `_MAX_BLOCKS` sentence, and it passes identically at either
    depth cap. The number is pinned ABSOLUTELY -- a bound checked against a
    fixture computed from itself is the round-48 shape this suite exists to
    refuse.
    """
    assert office._MAX_TABLE_DEPTH == 4


def test_the_row_number_gutter_is_bounded_by_excels_last_row_and_not_by_itself():
    """Clause (4) of the grid invariant reads `office._MAX_ROW_NUMBER`, and the
    `_HOSTILE_SHEETS` entry that exercises it is written as
    `_MAX_ROW_NUMBER + 1`.

    Both move when the constant moves, which is round 48's finding verbatim --
    "a guard derived from the constant it pins cannot see that constant
    loosen" -- sitting inside the invariant built to end that class. With
    `_MAX_ROW_NUMBER = 10**300` the entire suite stayed green while a workbook
    printed row 9,999,999 in a gutter whose own note calls these "the sheet's
    own addresses". Excel's last row is a fixed external fact, so the guard is
    the fact.
    """
    assert office._MAX_ROW_NUMBER == 1_048_576, "XFD1048576 is the last cell Excel has"


def test_the_read_bounds_are_pinned_absolutely() -> None:
    """The four survivors of the round-50 mutation survey, in absolute values.

    `test_the_display_budgets_are_small_enough_to_be_budgets` pins seven of
    `office.py`'s display budgets against one absolute ceiling; a 20-constant
    survey (each loosened 10x, oracle `test_office_preview.py` +
    `test_wiki_views.py`) left seven survivors, and three of them survived
    absurd values -- `_MAX_ROW_NUMBER` at `10**300`, `_MAX_SECTIONS_COMPARED`
    at `10**9`, `_MAX_TABLE_DEPTH` at `10**6`. Everything a guard derived from
    itself is the only thing checking belongs here, stated as the number and
    not as an expression over the constant.

    The three parse bounds are new in round 50 and are the reason the ceilings
    below hold at all, so they are pinned the same way: they are what stands
    between `_MEMBER_BYTE_LIMIT` bytes READ and the 138 MB, 46.9 MB and 72.3 MB
    of live `ElementTree` those bytes used to become.
    """
    assert office._MAX_LIVE_ELEMENTS == 24_000
    assert office._MAX_DOCUMENT_ELEMENTS == 24_000
    assert office._MAX_ELEMENT_DEPTH == 64
    # The same rule for the three index parts that do not stream, and the
    # slice `_elements()` tests it between -- which is the only thing deciding
    # how far past 24,000 the worst shape gets to build. At 64 KiB the opening
    # chain built 43,690 elements and 13.9 MB, over `_SHEET_COST_CEILING`; at
    # 8 KiB it is ~2,700 past the cap.
    assert office._MAX_INDEX_ELEMENTS == 24_000
    assert office._INDEX_CHUNK_BYTES == 8 * 1024
    assert office._MAX_SECTIONS_COMPARED == 64
    assert office._MAX_ROWS == 1000
    assert office._MIN_SHEET_CELLS == 2_000
    assert office._MAX_GRID_TEXT == 200_000


def test_a_worksheet_of_elements_no_reader_wants_still_stops_being_read(tmp_path):
    """`_stream_sheet()` cleared `<row>` and left everything else standing.

    `truncated` is set by the ARRIVAL of a `<row>`, so a part holding NO row at
    all met no display cap and the walker fed the parser every byte up to
    `_MEMBER_BYTE_LIMIT`. Measured: 419,430 `<a b="1"/>` inside `<sheetData>`
    is a 9,109-byte attachment, 138,381,127 bytes of traced heap and 5.7 s of
    one unauthenticated GET, answering a fragment that says the sheet is empty
    -- the module docstring's guard 1 ("nothing is ever *expanded* whole
    either") false in the one case no cap could see.
    """
    body = "<sheetData>" + '<a b="1"/>' * 419430 + "</sheetData>"
    source = _xlsx(tmp_path / "junk-sheet.xlsx", [("S", body)])
    assert source.stat().st_size < 20_000

    preview = None

    def read():
        nonlocal preview
        preview = office.preview(source)

    peak = _peak_bytes(read)

    assert peak <= _SHEET_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"
    assert preview.sheets[0].capped
    assert any("reading stopped" in note for note in preview.notes)


def test_a_document_that_closes_nothing_is_bounded_while_it_is_still_open(tmp_path):
    """End events arrive innermost-first, so a nesting chain closes NOTHING
    until it ends.

    Every cap `_document_blocks()` had was tested against what had closed, so
    90,000 levels of `<w:tbl><w:tr><w:tc>` -- a 9,458-byte attachment -- drained
    8,086 elements while holding 72,283,740 bytes. Round 49's `tables >
    _MAX_BLOCKS` fixed the clock and could not fix the read, because the cap is
    applied after its cost is paid. `_XmlPart(track_depth=True)` counts start
    events, so the chain is bounded while it is still open.
    """
    depth = 90000
    source = _docx(tmp_path / "deep-chain.docx", "<w:tbl><w:tr><w:tc>" * depth + "</w:tc></w:tr></w:tbl>" * depth)
    assert source.stat().st_size < 20_000

    preview = None

    def read():
        nonlocal preview
        preview = office.preview(source)

    peak = _peak_bytes(read)

    assert peak <= _DOCUMENT_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"
    assert preview.notes[0].startswith("This document nests its markup deeper than a preview reads")


def test_a_document_whose_only_block_never_closes_is_still_shown(tmp_path):
    """A cap that lands INSIDE a block used to drop the whole block.

    A 5,000-row table is 36,423 bytes and passes `_MEMBER_BYTE_LIMIT` before
    its `</w:tbl>` arrives, so nothing was ever appended and the reader was
    told "No readable text could be found in this document" about a file made
    of nothing but text. The rows past `_MAX_TABLE_ROWS` were never going to be
    drawn, so the table this reader already has is what it shows.
    """
    body = (
        "<w:tbl>" + ("<w:tr>" + "<w:tc><w:p><w:r><w:t>c</w:t></w:r></w:p></w:tc>" * 40 + "</w:tr>") * 5000 + "</w:tbl>"
    )

    preview = office.preview(_docx(tmp_path / "endless-table.docx", body))

    assert [block.kind for block in preview.blocks] == ["table"]
    assert len(preview.blocks[0].rows) == office._MAX_TABLE_ROWS
    assert preview.notes[0].startswith("This document stores more data than a preview reads")


def test_a_document_a_preview_stopped_reading_before_any_text_says_which(tmp_path):
    """ "No readable text could be found in this document" is a claim about the
    FILE.

    It is false when the walk stopped at one of this reader's own caps before
    reaching any block, which is the `_read_spreadsheet()` distinction (a total
    sheet-list cut) arriving on the document half.
    """
    section = (
        "<w:p><w:pPr><w:sectPr>"
        '<w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"/>'
        "</w:sectPr></w:pPr></w:p>"
    )
    source = _docx(tmp_path / "all-sections.docx", section * 28000 + _paragraph("the last word"))

    with pytest.raises(office.OfficePreviewError) as raised:
        office.preview(source)

    assert str(raised.value) == (
        "This document stores more markup than a preview reads, so reading stopped after 0 blocks."
    )


def test_one_endless_table_row_is_bounded_before_the_row_ends(tmp_path):
    """`_trim_row()` runs at `</w:tr>`, so it cannot bound ONE row.

    A single row of 200,000 `<w:tc/>` is a 2,550-byte attachment and was
    17,885,670 bytes of heap -- the same shape the per-row trim was written for
    with the split it happens not to use. `_MAX_DOCUMENT_ELEMENTS` is checked
    once per 64 KiB chunk and waits for nothing to close.
    """
    source = _docx(tmp_path / "endless-row.docx", "<w:tbl><w:tr>" + "<w:tc/>" * 200000 + "</w:tr></w:tbl>")
    assert source.stat().st_size < 5_000

    peak = _peak_bytes(lambda: office.preview(source))

    assert peak <= _DOCUMENT_COST_CEILING, f"{peak} bytes of heap out of a {source.stat().st_size}-byte attachment"


# -- round 52 ------------------------------------------------------------------


def test_an_ecma_376_toggle_switched_off_is_not_emphasis(tmp_path):
    r"""`<w:b w:val="0"/>` is bold OFF, and it was read as bold ON.

    `<w:b>`/`<w:i>` are `CT_OnOff` toggles, not markers: presence is not the
    value. `w:val="0"`/`"false"`/`"off"` is the ONLY way a run turns bold off
    against a style that carries it, which is what Word writes when an author
    un-bolds one clause of a bold heading and what `python-docx` writes for
    `run.bold = False`. Reading `find(...) is not None` emitted `<strong>` for
    exactly the runs the file says are not bold -- the file's own emphasis map
    inverted, and announced to a screen reader as emphasis too, under a note
    that promises the file's bold is what is shown.

    `w:val="on"` is here because it is the spelling the fix could have lost:
    `ST_OnOff` is `xsd:boolean` UNIONED with `on`/`off`, and a toggle read
    through a boolean test that does not know the word answers False for it.
    """
    body = (
        "<w:p>"
        "<w:r><w:rPr><w:b/></w:rPr><w:t>bare</w:t></w:r>"
        '<w:r><w:rPr><w:b w:val="1"/></w:rPr><w:t>one</w:t></w:r>'
        '<w:r><w:rPr><w:b w:val="on"/></w:rPr><w:t>on</w:t></w:r>'
        '<w:r><w:rPr><w:b w:val="0"/></w:rPr><w:t>zero</w:t></w:r>'
        '<w:r><w:rPr><w:b w:val="false"/></w:rPr><w:t>false</w:t></w:r>'
        '<w:r><w:rPr><w:b w:val="off"/></w:rPr><w:t>off</w:t></w:r>'
        "<w:r><w:rPr><w:i/></w:rPr><w:t>it</w:t></w:r>"
        '<w:r><w:rPr><w:i w:val="0"/></w:rPr><w:t>notit</w:t></w:r>'
        "</w:p>"
    )

    preview = office.preview(_docx(tmp_path / "toggles.docx", body))

    (block,) = preview.blocks
    assert [(run.text, run.bold, run.italic) for run in block.runs] == [
        ("bare", True, False),
        ("one", True, False),
        ("on", True, False),
        ("zero", False, False),
        ("false", False, False),
        ("off", False, False),
        ("it", False, True),
        ("notit", False, False),
    ]
    fragment = _fragment(preview)
    assert "<strong>zero</strong>" not in fragment and "<em>notit</em>" not in fragment


def test_a_spreadsheet_font_toggle_switched_off_is_not_bold(tmp_path):
    """The same inversion on the spreadsheet half, where `_format_kinds()` read
    `<font><b/></font>` by presence.

    It is the note two screens down that makes this cost something: "Cell
    colours, borders, italics and the file's own column widths are not shown;
    bold is" is a promise about the file, and a cell the file says is NOT bold
    was the one drawn bold.
    """
    styles = (
        f"<styleSheet {_SHEET_NS}>"
        '<fonts count="4"><font/><font><b/></font><font><b val="0"/></font><font><b val="false"/></font></fonts>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0"/></cellStyleXfs>'
        '<cellXfs count="4">'
        '<xf numFmtId="0" fontId="0"/><xf numFmtId="0" fontId="1"/>'
        '<xf numFmtId="0" fontId="2"/><xf numFmtId="0" fontId="3"/>'
        "</cellXfs></styleSheet>"
    )
    row = "".join(
        f'<c r="{letter}1" s="{index}" t="inlineStr"><is><t>{letter}</t></is></c>'
        for index, letter in enumerate("ABCD")
    )
    source = _xlsx(tmp_path / "fontoff.xlsx", [("S", _rows(f'<row r="1">{row}</row>'))], styles=styles)

    preview = office.preview(source)

    (sheet,) = preview.sheets
    assert [(cell.text, cell.bold) for cell in sheet.rows[0].cells] == [
        ("A", False),
        ("B", True),
        ("C", False),
        ("D", False),
    ]
    assert '<td class="office-b">C</td>' not in _fragment(preview)


def test_a_ruby_reading_is_not_part_of_the_sentence(tmp_path):
    """`<w:ruby>` is the document twin of the `<rPh>` bug `_si_text()` fixed.

    A phonetic guide -- 윗주 달기 in Korean Word, furigana in Japanese Word --
    is `<w:rt>READING</w:rt><w:rubyBase>TEXT</w:rubyBase>`, and both halves
    hold ordinary `<w:r>` elements. `_own_runs()` walked every descendant, so
    the reading came out FIRST and was concatenated into the running sentence:
    `漢字` with the reading `한자` read `한자漢字`, a word that is in no
    document. That is manufactured text, which is the standard `_run_text()`
    keeps `<w:noBreakHyphen/>` for -- and it matters here specifically because
    this wiki's content is substantially Korean and a CJK IME writes the
    element by itself.
    """
    ruby = (
        "<w:ruby><w:rubyPr/>"
        "<w:rt><w:r><w:t>한자</w:t></w:r></w:rt>"
        "<w:rubyBase><w:r><w:t>漢字</w:t></w:r></w:rubyBase>"
        "</w:ruby>"
    )
    body = f"<w:p><w:r><w:t>회의는 </w:t></w:r>{ruby}<w:r><w:t> 로 적는다.</w:t></w:r></w:p>"

    preview = office.preview(_docx(tmp_path / "ruby.docx", body))

    (block,) = preview.blocks
    assert [run.text for run in block.runs] == ["회의는 ", "漢字", " 로 적는다."]
    assert "한자" not in _fragment(preview)


def test_a_worksheet_holding_only_a_drawing_is_not_a_tab_asserting_it_is_empty(tmp_path):
    """`_UNDRAWN_SHEET_KINDS` is keyed on the relationship `Type`, and the
    ordinary dashboard sheet is not a chart SHEET.

    Excel's own chart-on-a-sheet -- and `openpyxl`'s `ws.add_chart()` -- writes
    an ordinary `Type=.../worksheet` part with an empty `<sheetData>` and a
    `<drawing r:id>`. The type-keyed skip cannot see it, so the macro printed
    "This sheet is empty." about the tab that is the point of the workbook:
    the exact false statement that constant exists to stop, through the
    commoner route. `_media_note()` could not hedge it either -- it counts
    `xl/media/` members and a chart has none, so the sentence arrived with
    nothing beside it.
    """
    grid = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>v</t></is></c></row>')
    source = _xlsx(
        tmp_path / "chartws.xlsx",
        [("데이터", grid), ("차트", f'<sheetData/><drawing {_R_NS} r:id="rId1"/>')],
    )

    preview = office.preview(source)

    assert [sheet.name for sheet in preview.sheets] == ["데이터"]
    assert "“차트”: this sheet holds only a chart or a picture, which a preview does not draw." in preview.notes
    assert "This sheet is empty" not in _fragment(preview)


def test_a_drawing_on_a_sheet_that_has_rows_keeps_its_tab(tmp_path):
    """The other half, and the failure direction this rule chooses: nothing
    about a sheet with rows on it is false, so the grid is drawn and the tab
    stays. Only a sheet whose whole content is a drawing is the one the macro
    would have called empty."""
    grid = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>v</t></is></c></row>')
    source = _xlsx(tmp_path / "picrows.xlsx", [("S", grid + f'<drawing {_R_NS} r:id="rId1"/>')])

    preview = office.preview(source)

    assert [sheet.name for sheet in preview.sheets] == ["S"]
    assert not [note for note in preview.notes if "holds only a chart" in note]


def test_a_workbook_of_nothing_but_drawings_says_so_instead_of_showing_no_grid(tmp_path):
    """Dropping the last tab would leave a workbook pane with no sheet in it,
    which is the shape `_read_spreadsheet()`'s own "no sheets" refusal exists
    for. Said as what it is, rather than as "No sheets could be found in this
    file", which is a claim about the FILE and false here."""
    source = _xlsx(tmp_path / "alldrawings.xlsx", [("차트", f'<sheetData/><drawing {_R_NS} r:id="rId1"/>')])

    with pytest.raises(office.OfficePreviewError) as raised:
        office.preview(source)

    assert str(raised.value) == (
        "Every sheet a preview reads from this workbook holds only a chart or a picture, which a preview does not draw."
    )


def test_a_binding_gutter_is_a_page_this_preview_has_no_sheet_for(tmp_path):
    """`w:gutter` is extra space added ON TOP of `w:left`/`w:right`, on one
    edge, so it never disturbs the left/right pair check -- and the comment at
    that check claimed binding gutters "land here, and are reported".

    Word's measure for Letter with 1in margins and a half-inch gutter is
    12240 - 1440 - 1440 - 720 = 8640 twips = 576px; this preview lays out
    816 - 2x96 = 624px, 8.3% wider, and `paginate()` divides by it -- under a
    note telling the reader the page size is the file's own. A gutter is
    asymmetric by construction and `office.css` has one symmetric margin class
    per step, so the honest answer is `_page_setup()`'s own rule: reject,
    never clamp, and say which sheet the reader is on.

    The control is byte-identical but for the gutter's value, so nothing but
    the gutter can be what moved the answer.
    """
    margins = 'w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720"'
    bound = _docx(tmp_path / "bound.docx", _paragraph("body") + _sect(_LETTER, f'{margins} w:gutter="720"'))
    unbound = _docx(tmp_path / "unbound.docx", _paragraph("body") + _sect(_LETTER, f'{margins} w:gutter="0"'))

    bound_preview, unbound_preview = office.preview(bound), office.preview(unbound)

    assert unbound_preview.page_class == "office-pg-letter office-pmv-4 office-pmh-4"
    assert bound_preview.page_class == ""
    assert (
        "The page size and margins are this preview's own; the file's own page setup could not be shown."
        in bound_preview.paper_notes
    )


def test_a_hidden_sheet_past_the_sheet_cap_is_not_reported_as_shown(tmp_path):
    """ "Rows, columns and sheets the file hides are shown here" is a sentence
    about what is IN FRONT OF THE READER.

    `_sheet_targets()` set one flag for every sheet it resolved and
    `_read_spreadsheet()` then drew only the first `_MAX_SHEETS`, so a workbook
    with a hidden lookup sheet at the end -- an ordinary shape -- printed the
    sentence with nothing hidden on screen at all. A reader who trusts it goes
    looking through four grids for rows Excel would not show, and there are
    none. `_SheetList.hidden`'s own docstring said the flag meant one IS on
    screen.

    Both directions, because the fix must not go the other way: hidden at
    position 2 is on screen and still says so.
    """
    body = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>v</t></is></c></row>')

    def sheets(hidden_position: int):
        entries = [
            (f"S{index}", f"{_REL_TYPE}/worksheet", "hidden" if index == hidden_position else "")
            for index in range(1, 7)
        ]
        return office.preview(_workbook_of_kinds(tmp_path / f"h{hidden_position}.xlsx", entries, body))

    offscreen, onscreen = sheets(5), sheets(2)

    assert [sheet.name for sheet in offscreen.sheets] == ["S1", "S2", "S3", "S4"]
    assert "Showing the first 4 of 6 sheets." in offscreen.notes
    assert not [note for note in offscreen.notes if "hides" in note], offscreen.notes
    assert "Rows, columns and sheets the file hides are shown here; Excel does not show them." in onscreen.notes


def test_a_paragraph_word_draws_no_marker_for_is_not_a_list_item(tmp_path):
    r"""Two shapes Word writes, both of which came out as bullets.

    `<w:numPr><w:numId w:val="0"/></w:numPr>` is numbering REMOVED (ECMA-376
    §17.9.18: a `numId` of 0 means none is applied). It is the direct
    formatting Word writes to take one paragraph out of a list whose numbering
    it inherits from its style -- an un-numbered note under the previous item
    -- and nothing here read `<w:numId>` at all, so `_group_lists()` folded it
    in as a second `<li>` and changed what the list contains.

    `<w:pStyle w:val="ListParagraph"/>` with no `<w:numPr>` is Word's indent
    style, applied by every paste and every converter; `startswith("list")`
    made a bullet of it, so ordinary prose rendered as a one-item list.

    The note this preview prints ("List markers are this preview's own; the
    file's own numbering is not read") covers a marker of the wrong KIND. It
    does not cover a marker where the file has none.
    """
    numbered = '<w:pPr><w:pStyle w:val="ListParagraph"/><w:numPr><w:ilvl w:val="0"/></w:numPr></w:pPr>'
    removed = (
        '<w:pPr><w:pStyle w:val="ListParagraph"/><w:numPr><w:ilvl w:val="0"/><w:numId w:val="0"/></w:numPr></w:pPr>'
    )
    indented = '<w:pPr><w:pStyle w:val="ListParagraph"/><w:ind w:left="720"/></w:pPr>'
    body = "".join(
        f"<w:p>{properties}<w:r><w:t>{text}</w:t></w:r></w:p>"
        for properties, text in ((numbered, "item"), (removed, "note"), (indented, "prose"))
    )

    preview = office.preview(_docx(tmp_path / "markers.docx", body))

    assert [block.kind for block in preview.blocks] == ["list", "paragraph", "paragraph"]
    assert [item.runs[0].text for item in preview.blocks[0].items] == ["item"]
    assert [block.runs[0].text for block in preview.blocks[1:]] == ["note", "prose"]


@pytest.mark.parametrize(
    ("serial", "expected"),
    [
        # Written out, never computed from `_EXCEL_EPOCH` or
        # `_EXCEL_LEAP_SERIAL`: a test that derives its expectation from the
        # constant it pins moves with the constant and pins nothing. Serial 1
        # is the first day of Excel's 1900 system; 59 and 61 are the days
        # either side of the one that never happened; 60 IS that day, which
        # Excel draws and `datetime` cannot hold; 45000 is an ordinary modern
        # date, where the two-day epoch is already correct and nothing moves.
        ("1", "1900-01-01"),
        ("59", "1900-02-28"),
        ("60", "1900-02-29"),
        ("61", "1900-03-01"),
        ("45000", "2023-03-15"),
    ],
    ids=["first day", "the day before", "the day that never was", "the day after", "an ordinary date"],
)
def test_an_excel_date_serial_below_the_phantom_leap_day_is_the_date_excel_shows(tmp_path, serial, expected):
    """`_EXCEL_EPOCH` is two days back so that serials from 61 on absorb
    Excel's phantom 29 February 1900 -- which makes every serial from 1 to 59
    one day EARLY, and makes 59 and 60 render the same date.

    Not an approximation: `_format_kinds()`' own docstring justifies converting
    anything at all on the ground that "showing 46260 where Excel shows a date
    is not an approximation at all -- it is a different fact", and a date one
    day off is the same kind of different fact. `openpyxl`, the writer this
    suite's fixtures are modelled on, disagreed with this reader on exactly
    that range.
    """
    source = _xlsx(
        tmp_path / "serials.xlsx",
        [("S", _rows(f'<row r="1"><c r="A1" s="1"><v>{serial}</v></c></row>'))],
        styles=_STYLES,
    )

    preview = office.preview(source)

    assert preview.sheets[0].rows[0].cells[0].text == expected


def test_the_grid_note_describes_the_layout_the_stylesheet_actually_ships(tmp_path):
    """The note every spreadsheet reader sees used to say "Every column is the
    same width here, so a value wider than its column is cut off on screen",
    and both clauses were false.

    `table.office-grid` is `table-layout: fixed` AND `width: max-content`.
    Under a max-content table the per-cell `width: 9rem` is a floor, not a
    ceiling: a column whose content is wider is laid out at its content width.
    Measured in Chromium with the shipped declarations and a 1,999-character
    cell in column B of three -- header widths [54, 144, 23476, 144] px, the
    long `<td>` 23,476px wide with `scrollWidth == clientWidth`. So the
    columns are not all the same width, nothing is cut off, and the
    `overflow: hidden; text-overflow: ellipsis` pair on grid cells is dead for
    this purpose.

    Pinned as the note plus the two declarations the note now describes,
    because the sentence is only true while both are what `office.css` ships:
    restoring the old claim, or making the table anything but `max-content`,
    has to break something here.
    """
    office_css = (_TEMPLATES / "office.css").read_text(encoding="utf-8")
    grid = office_css[office_css.index("table.office-grid {") :].split("}")[0]
    cells = office_css[office_css.index("table.office-grid td, table.office-grid th {") :].split("}")[0]
    source = _xlsx(
        tmp_path / "grid.xlsx", [("S", _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>v</t></is></c></row>'))]
    )
    notes = office.preview(source).notes

    assert "width: max-content" in grid and "table-layout: fixed" in grid
    assert "width: 9rem" in cells
    assert (
        "Columns here are a fixed width of this preview's own, widened to fit a longer value, "
        "so a wide sheet scrolls sideways rather than wrapping." in notes
    )
    assert not [note for note in notes if "cut off on screen" in note or "Every column is the same width" in note]


def test_the_index_element_cap_admits_one_eight_kibibyte_slice_and_not_a_sixty_four_kibibyte_chunk():
    """`_MAX_INDEX_ELEMENTS` is checked once per `_INDEX_CHUNK_BYTES` slice,
    and its comment said "once per 64 KiB chunk like every other cap here" --
    describing the design the commit that added `_INDEX_CHUNK_BYTES` rejected.

    Every number here is written out rather than derived from the constants,
    which is the point: a reader budgeting headroom off the old sentence got
    an overshoot of 8,767 where the real one is 575, a factor of fifteen, and
    the obvious "fix" for the mismatch is to feed 64 KiB again -- reinstating
    the 13.9 MB shape `_INDEX_CHUNK_BYTES` exists to prevent.
    """
    worst = b"<r>" + b"<a/>" * 131_070 + b"</r>"
    assert len(worst) == 524_287

    elements, capped = office._elements(worst)

    assert capped
    assert len(elements) == 24_575
