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
import zipfile
from pathlib import Path

import pytest

from wiki_api import office, render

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

    Asserted as an exact set rather than as a stopwatch, and this is the
    whole-column case rather than the whole-SHEET one (`A1:XFD1048576`, 17
    billion coordinates, measured at >2.4 GB of RSS and still climbing when the
    process was killed at 40 s) for a practical reason: a bomb that never
    returns hangs a suite instead of failing it. Against the unfixed function
    this fails in a fifth of a second with a 1,048,575-element set.
    """
    rows = [(number, [office.Cell(text="one")]) for number in range(3)]
    elements = office._elements(f'<mergeCells {_SHEET_NS}><mergeCell ref="A1:A1048576"/></mergeCells>'.encode())

    spans, covered = office._merge_map(elements, rows)

    assert covered == {(1, 0), (2, 0)}, "only cells this preview renders can be covered"
    assert spans == {(0, 0): (1048576, 1)}, "the anchor keeps the height the file declared; _apply_merges clamps it"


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

    assert [(cell.text, cell.colspan) for cell in row] == [("one", 1)]


def test_a_cell_value_that_is_not_a_finite_number_shows_what_the_file_stored(tmp_path):
    """`float()` accepts `1e999` and `nan` and answers `inf`/`nan`, which the
    `int(value)` inside `_plain_number()` then refuses -- `OverflowError` and
    `ValueError`, unhandled, out of a route whose contract is 200-with-a-reason.
    A `<v>` element is two dozen bytes."""
    body = _rows('<row r="1"><c r="A1"><v>1e999</v></c><c r="B1"><v>nan</v></c><c r="C1"><v>-1e999</v></c></row>')
    source = _xlsx(tmp_path / "notanumber.xlsx", [("S", body)])

    (row,) = office.preview(source).sheets[0].rows

    assert [cell.text for cell in row] == ["1e999", "nan", "-1e999"]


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
    assert preview.sheets[0].truncated is True
    assert any("only the first" in note for note in preview.notes)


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

    assert [cell.text for cell in rows[0]] == ["top"]
    assert rows[0][0].colspan == 1, "the first row is not the merged one"
    assert [(cell.text, cell.colspan) for cell in rows[1]] == [("merged", 2)]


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

    assert row[0].rowspan == 1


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

    assert [[cell.text for cell in row] for row in rows] == [["one", "two", "three"], ["x", "y", "z"]]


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

    assert len(exact_preview.sheets[0].rows[0]) == office._MAX_COLUMNS
    assert not [note for note in exact_preview.notes if "columns" in note]
    assert len(over_preview.sheets[0].rows[0]) == office._MAX_COLUMNS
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

    assert [cell.text for cell in row] == ["2026-08-26", "42.37%", "1.23457e+06"]
    assert all(cell.numeric for cell in row)


def test_a_formula_cell_with_no_cached_value_is_blank_and_the_notes_say_why(tmp_path):
    """openpyxl and plenty of other exporters write no cached value. Showing
    `=SUM(B4:C4)` to a reader would be worse than showing nothing; showing
    nothing without saying so would be worse than both."""
    body = _rows('<row r="1"><c r="A1"><f>SUM(B1:C1)</f><v></v></c></row>')
    source = _xlsx(tmp_path / "formula.xlsx", [("S", body)])

    preview = office.preview(source)

    assert preview.sheets[0].rows[0][0].text == ""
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

    assert [cell.text for cell in row] == ["shared", "inline", "TRUE", "#DIV/0!"]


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
    assert sheets[0].rows[0][0].text == "first"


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
