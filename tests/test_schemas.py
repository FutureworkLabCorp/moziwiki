"""Direct tests for Pydantic-level validation (GPC-188 review findings)."""

import pytest
from pydantic import ValidationError

from moziwiki.schemas import PageWriteRequest


def test_content_within_limit_is_accepted() -> None:
    PageWriteRequest(content="x" * 100)


def test_content_over_limit_is_rejected() -> None:
    with pytest.raises(ValidationError):
        PageWriteRequest(content="x" * 20_000_001)


def test_message_within_limit_is_accepted() -> None:
    PageWriteRequest(content="x", message="m" * 2000)


def test_message_over_limit_is_rejected() -> None:
    with pytest.raises(ValidationError):
        PageWriteRequest(content="x", message="m" * 2001)


def test_message_defaults_to_empty_string() -> None:
    assert PageWriteRequest(content="x").message == ""


def test_message_size_cap_is_measured_in_utf8_bytes_not_characters() -> None:
    """Regression test for a confirmed round-31 audit finding:
    PageWriteRequest.message's 2000 cap used to be enforced via a bare
    Pydantic `Field(max_length=2000)`, which counts Python string length
    (Unicode CODE POINTS), not UTF-8 byte size -- exactly the same bug
    `_content_must_not_exceed_byte_cap` was already fixed for in round 26
    (see test_content_size_cap_is_measured_in_utf8_bytes_not_characters in
    test_pages.py). For 3-byte-per-character content (Korean, this
    deployment's real content per the futureworklab.co.kr domain), a
    2000-character commit message is ~6000 real UTF-8 bytes and used to
    sail through the char-based cap untouched -- 3x the documented bound.
    Now measured directly via `len(message.encode("utf-8"))`."""
    with pytest.raises(ValidationError):
        # 2000 Korean characters = 6000 UTF-8 bytes -- well over the
        # 2000-byte cap despite being exactly at the OLD 2000-*character*
        # cap that used to let this through.
        PageWriteRequest(content="x", message="김" * 2000)


def test_message_size_cap_still_accepts_korean_message_under_the_byte_cap() -> None:
    """Regression guard for the fix above: legitimate, well-under-the-cap
    Korean messages must not be penalized by the byte-based measurement --
    only messages that genuinely exceed the documented 2000-byte bound."""
    PageWriteRequest(content="x", message="안녕하세요")


def test_content_field_has_openapi_description_of_its_byte_cap() -> None:
    """Regression test for a confirmed low-severity round-32 audit
    finding: `content`'s own `Field(...)` had no `description=` at all,
    unlike the sibling `message` field (fixed in round 31), leaving a
    codegen consumer with no way to discover the ~20,000,000-byte cap
    from the generated OpenAPI spec itself."""
    from moziwiki.main import app

    schema = app.openapi()["components"]["schemas"]["PageWriteRequest"]
    assert "description" in schema["properties"]["content"]
    assert "20000000" in schema["properties"]["content"]["description"]


# -- round 52 ---------------------------------------------------------------


def test_the_content_byte_cap_is_inclusive_at_exactly_twenty_million() -> None:
    """Regression test for a confirmed round-52 audit finding: the cap's
    BOUNDARY was untested. `size > _MAX_CONTENT_BYTES` mutated to `>=`
    survived the whole suite -- the sibling tests above drive `100` and
    `20_000_001`, and neither of them can see the one value the comparison
    operator decides.

    It is not an equivalent change. `_MAX_CONTENT_BYTES` bytes exactly is
    accepted today and would be rejected mutated, with the message "content
    is too large (20000000 UTF-8 bytes) -- the cap is 20000000 bytes": a
    sentence stating the size equals the cap while calling it too large. The
    `Field` description shipped to every OpenAPI and MCP consumer says
    "Capped at 20000000 UTF-8 bytes", so the inclusive reading IS the
    published contract.

    Both numbers are written out as ABSOLUTE values rather than as
    `_MAX_CONTENT_BYTES` and `_MAX_CONTENT_BYTES + 1`. A boundary test
    derived from the constant it pins passes for any value of that constant,
    which is the failure mode this test exists to prevent -- retuning the cap
    must be a deliberate, visible edit here and in the field description.

    Fails rather than hangs either way: both rows are a single constructor
    call."""
    from moziwiki.schemas import _MAX_CONTENT_BYTES

    assert _MAX_CONTENT_BYTES == 20_000_000, "the published contract's number, pinned outright"

    at_the_cap = PageWriteRequest(content="a" * 20_000_000)
    assert len(at_the_cap.content) == 20_000_000

    with pytest.raises(ValidationError) as over:
        PageWriteRequest(content="a" * 20_000_001)
    assert "20000001" in str(over.value)


def test_check_links_content_carries_the_same_byte_cap_as_the_write_it_precedes() -> None:
    """Regression test for a confirmed round-52 audit finding:
    `CheckLinksRequest.content` was a bare `str` with no bound of any kind,
    while `PageWriteRequest.content` -- the same field name, for the same
    markdown, one class up in the same file -- was capped at 20,000,000
    UTF-8 bytes with a written rationale that applies verbatim.

    `POST /check-links` does strictly MORE per-byte work with the body than
    the PUT does: the whole wikilink extraction pipeline, then the asset
    scan, both before any answer exists. Re-measured for round 52 through the
    real app: 0.25 MB -> 0.7 s, 1 MB -> 2.7 s, 4 MB -> 9.8 s, linear, with
    process RSS climbing alongside -- against a PUT of the same body that is
    a 422 in milliseconds. There is no authentication in front of it.

    The cap is deliberately EQUAL to the write cap and not tighter: this
    route's whole purpose is to check content that is about to be written, so
    a body the write surface accepts has to be checkable, or the caller is
    sent to save the page unchecked. Both boundary values are absolute, for
    the reason the sibling test above states."""
    from moziwiki.schemas import CheckLinksRequest

    at_the_cap = CheckLinksRequest(content="a" * 20_000_000)
    assert len(at_the_cap.content) == 20_000_000

    with pytest.raises(ValidationError) as over:
        CheckLinksRequest(content="a" * 20_000_001)
    assert "20000001" in str(over.value)

    from moziwiki.main import app

    described = app.openapi()["components"]["schemas"]["CheckLinksRequest"]["properties"]["content"]["description"]
    assert "20000000" in described, "a codegen consumer has to be able to discover the cap from the spec"
