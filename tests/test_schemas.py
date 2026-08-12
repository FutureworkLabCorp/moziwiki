"""Direct tests for Pydantic-level validation (GPC-188 review findings)."""

import pytest
from pydantic import ValidationError

from wiki_api.schemas import PageWriteRequest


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
    from wiki_api.main import app

    schema = app.openapi()["components"]["schemas"]["PageWriteRequest"]
    assert "description" in schema["properties"]["content"]
    assert "20000000" in schema["properties"]["content"]["description"]
