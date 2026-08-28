"""Tests for `tools/import-linkbrain-wiki/convert_wiki.py`'s anchor pass.

The converter is a one-shot import tool, not wiki engine code, and it had no
automated coverage -- which is how a rewrite that injects wikilink markup into
mermaid diagram source shipped into 7 live vault pages without anything
reporting a problem. Its output IS the vault, so a wrong rewrite here is a
silent corruption of content the wiki then serves.

What is pinned is the one property that failed: `link_anchors()` rewrites
PROSE, and everything that is not prose -- code, and the interior of a link
that already exists -- is copied through byte for byte. That is the converter
side of the rule `markup._mask_code()` enforces on the engine side (AGENTS.md,
"The extractors must agree with the renderer about code").

Loaded by path: `tools/` is not a package and the module is normally run as a
script, so importing it any other way would be testing a copy of it.
"""

from __future__ import annotations

import importlib.util
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

TOOL = Path(__file__).resolve().parent.parent / "tools" / "import-linkbrain-wiki" / "convert_wiki.py"


@pytest.fixture(scope="module")
def cw() -> ModuleType:
    spec = importlib.util.spec_from_file_location("convert_wiki", TOOL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: One page that owns both a numbered section and a decision heading, which is
#: what makes rule 3 (the same-page fallback) eligible to fire at all.
HEADINGS = {
    "This-Page": {"3": "3. 이 페이지의 3절", "4": "4. 네 번째 절", "D10": "D10. 결정 열"},
    "Other-Page": {},
}


def _line(cw: ModuleType, text: str) -> str:
    return cw._link_refs_in_line(text, "This-Page", HEADINGS, Counter())


def test_a_plain_same_page_reference_is_still_linked(cw: ModuleType) -> None:
    """The control. Everything below is a refusal, and a refusal is only worth
    anything if the thing being refused otherwise happens."""
    assert _line(cw, "아래 §3에서 다룬다") == "아래 [[#3. 이 페이지의 3절|§3]]에서 다룬다"


def test_a_reference_inside_a_fenced_block_is_left_exactly_as_it_is(cw: ModuleType) -> None:
    """The defect that shipped. `link_anchors()` walked `splitlines()` with no
    notion of block context, so a `§4` inside a ```mermaid fence was rewritten
    into `[[#4. …|§4]]` -- and this wiki does not render mermaid as source, it
    renders the diagram, so the markup came out as the visible label of a
    flowchart node. Measured in the vault: 13 such links across 7 pages, one of
    them splicing the section's full title into three nodes of one flowchart.
    """
    source = 'prose §3 here\n```mermaid\nE["일반 룰 평가 (§4)"]\n```\nafter §3\n'

    out = cw.link_anchors(source, "This-Page", HEADINGS, Counter())

    assert 'E["일반 룰 평가 (§4)"]' in out, out
    assert out.count("[[#") == 2, "the two prose references on either side are still linked"


def test_a_fence_closes_only_on_its_own_marker(cw: ModuleType) -> None:
    """A shorter or differently-spelled run of backticks inside a block does not
    end it -- otherwise the masking stops half way through the diagram and the
    rest of it is rewritten again."""
    source = '````mermaid\n```\nE["(§4)"]\n````\n§3\n'

    out = cw.link_anchors(source, "This-Page", HEADINGS, Counter())

    assert 'E["(§4)"]' in out, out
    assert out.count("[[#") == 1


def test_a_reference_inside_a_code_span_is_left_exactly_as_it_is(cw: ModuleType) -> None:
    """The same rule one scale down. The renderer gives code precedence over
    every inline rule, so a link written inside backticks is visible syntax that
    resolves to nothing."""
    assert _line(cw, "`§3` 은 코드 안이다") == "`§3` 은 코드 안이다"
    assert _line(cw, "`§3` 다음의 §3") == "`§3` 다음의 [[#3. 이 페이지의 3절|§3]]"


def test_a_reference_inside_an_existing_wikilink_never_becomes_a_nested_link(cw: ModuleType) -> None:
    """All three binding rules ask what came BEFORE a reference, and a reference
    inside a link has nothing before it: no link ENDS before it, so `preceding`
    came out empty and the same-page branch spliced a second wikilink into the
    middle of the first. mistune resolves the inner brackets, so the outer link
    is destroyed -- a silent corruption in output the README asserts is
    byte-reproducible from the source.

    Both shapes are real: the alias of a `[label](Page)` link pass 1 rewrote,
    and a page stem that begins with a decision number (`-` is a word boundary,
    so `\\bD[0-9]+\\b` matches inside `[[D10-Something]]`).
    """
    for line in (
        "- [[Other-Page|D10]] 참조한다",
        "- [[D10-Something]] 이 페이지",
        "표 | [[Other-Page|§3]] | 설명",
    ):
        assert _line(cw, line) == line, line

    assert "[[[[" not in _line(cw, "- [[D10-Something]] 이 페이지")


def test_the_adjacent_and_summary_rules_still_bind_across_a_link(cw: ModuleType) -> None:
    """The masking must not swallow the references that sit just OUTSIDE a link,
    which are rules 1 and 2 and the bulk of what this pass exists to convert."""
    headings = {**HEADINGS, "Other-Page": {"3": "3. 저쪽 페이지의 3절"}}

    out = cw._link_refs_in_line("- [[Other-Page]] §3 을 본다", "This-Page", headings, Counter())

    assert out == "- [[Other-Page]] [[Other-Page#3. 저쪽 페이지의 3절|§3]] 을 본다"
