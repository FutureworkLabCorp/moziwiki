"""Office attachment preview: the parser, the route, and the gate.

Every fixture in this file is built with `zipfile` and hand-written OOXML
rather than with `openpyxl`/`python-docx`. That is not asceticism -- it is the
only way to write the hostile cases at all (a zip bomb, a part that declares a
DTD, a member that keeps going past the read cap are all things a well-behaved
writer will not produce), and it keeps the suite free of the dependencies
`wiki_api/office.py` exists in order not to take.

The shapes below were checked against real files first: `report.xlsx` written
by openpyxl (inline strings, no `sharedStrings.xml`) and `report.docx` written
by python-docx, plus the same workbook re-saved with cached formula values.
Both writers' shapes appear here, because a preview that only reads one of them
is a preview that works on the files the tests made and not on the files a
reader has.
"""

import re
import tracemalloc
import zipfile
from html.parser import HTMLParser
from pathlib import Path

import pytest

from wiki_api import office, render, templating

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


def test_every_html_sink_in_the_page_scripts_is_declared():
    """The JS half of the trust boundary `test_every_markup_call_is_a_declared_
    trust_boundary` enforces for Python.

    That guard walks `wiki_api/**/*.py` for unescaped-markup constructors, and
    `test_every_safe_filter_in_a_template_is_argued_for` covers the template
    half -- but an `innerHTML =` inside `templates/js/*.js` is neither, and it
    puts a string into the page unescaped exactly as the other two do. This
    feature adds the first one in the codebase, so it adds the guard with it
    rather than leaving the third boundary to review.

    An allowlist of ONE line, keyed on the file and the sink, and requiring a
    `// XSS` comment in the same file: a second sink -- or the same one moved
    somewhere with no argument attached -- fails here.
    """
    scripts = Path(__file__).resolve().parent.parent / "wiki_api" / "templates" / "js"
    sinks = re.compile(r"\.(innerHTML|outerHTML|insertAdjacentHTML|srcdoc)\s*=|document\.write\(|\.srcdoc\s*=")
    declared = {("office_preview.js", "innerHTML")}

    found = set()
    for script in sorted(scripts.glob("*.js")):
        text = script.read_text(encoding="utf-8")
        # Comments are where the argument lives, so a comment naming the sink
        # is not itself a use of it.
        code = re.sub(r"//[^\n]*", "", text)
        for match in sinks.finditer(code):
            found.add((script.name, match.group(1) or "document.write"))
        if any(name == script.name for name, _sink in found) and "XSS" not in text:
            pytest.fail(f"{script.name} writes HTML into the DOM with no XSS argument in the file")

    assert found == declared, found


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
    elements = office._elements(f'<mergeCells {_SHEET_NS}><mergeCell ref="A1:A1048576"/></mergeCells>'.encode())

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
    every_column = office._elements(f"<mergeCells {_SHEET_NS}>{columns}</mergeCells>".encode())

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
    one process that serves the whole wiki."""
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
    deliberately does not, and `notes` says so."""
    body = _rows(
        '<row r="1"><c r="A1" s="1"><v>46260</v></c>'
        '<c r="B1" s="2"><v>0.4237</v></c>'
        '<c r="C1"><v>1234567.891</v></c></row>'
    )
    source = _xlsx(tmp_path / "formats.xlsx", [("S", body)], styles=_STYLES)

    (row,) = office.preview(source).sheets[0].rows

    assert [cell.text for cell in row.cells] == ["2026-08-26", "42.37%", "1.23457e+06"]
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

    assert kinds == ["heading", "paragraph", "paragraph", "list-item", "table"]
    assert preview.blocks[0].level == 1
    assert [(run.text, run.bold, run.italic) for run in preview.blocks[2].runs] == [
        ("bold", True, False),
        ("italic", False, True),
    ]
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
    from wiki_api.routers.assets import _content_disposition  # noqa: PLC0415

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


def test_every_row_of_every_real_vault_sheet_occupies_the_sheets_width():
    """The same property against the files a reader actually has, because the
    merge shapes an export produces are not the ones a fixture thinks of --
    `2026-집행원장.xlsx` opens with a whole-width title merge over a 38-column
    sheet and carries twelve three-wide month merges under it."""
    vault = Path(__file__).resolve().parent.parent / "wiki_data" / "attachments"
    workbooks = sorted(vault.glob("*.xlsx"))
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
#   2. `office.grid_cells(sheet)` is exactly the number of `<td>` that come
#      out, so the budget and the payload are the same quantity;
#   3. that quantity, workbook-wide, never exceeds `office._MAX_CELLS`;
#   4. every row number in the gutter is an address a spreadsheet could hold,
#      `1 <= n <= office._MAX_ROW_NUMBER`.
#
# `_HOSTILE_SHEETS` is where a new shape goes. Each entry is a workbook body
# that broke, or could break, one of the four -- so the next reader who finds
# a fifth adds a row there instead of a fifth test.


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


def _assert_grid_invariant(preview) -> str:
    """The four clauses above, against the REAL fragment. Returns it."""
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
    source = _xlsx(tmp_path / f"{shape.replace(' ', '-')}.xlsx", _HOSTILE_SHEETS[shape])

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
    """
    body = _rows('<row r="1"><c r="A1" t="inlineStr"><is><t>x</t></is></c></row>')
    source = _xlsx(tmp_path / "names.xlsx", [("N" * 900_001, body) for _ in range(office._MAX_SHEETS)])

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


def test_a_workbook_that_fits_the_budget_is_shown_whole(tmp_path):
    """The other half, and the reason the caps moved at all: the vault's own
    `2026-집행원장.xlsx` is 38 columns wide and 323 rows long, and was losing
    8 columns and 123 rows to caps that were never about safety. Under the
    shared budget it renders complete, and this is the test that fails if
    someone lowers `_MAX_COLUMNS` back to 30."""
    vault = Path(__file__).resolve().parent.parent / "wiki_data" / "attachments" / "2026-집행원장.xlsx"

    preview = office.preview(vault)

    assert [sheet.columns for sheet in preview.sheets][0] == 38
    ledger = [sheet for sheet in preview.sheets if len(sheet.rows) > 100][0]
    assert ledger.rows[-1].number == 323, "the last row the file has"
    assert not any(sheet.truncated or sheet.wide or sheet.capped for sheet in preview.sheets)
    assert not [note for note in preview.notes if "are shown" in note and "”" in note]
