"""Tests for `scripts/import-linkbrain-wiki/convert_wiki.py`'s anchor pass.

The converter is a one-shot import tool, not wiki engine code, and it had no
automated coverage -- which is how a rewrite that injects wikilink markup into
mermaid diagram source shipped into 7 live vault pages without anything
reporting a problem. Its output IS the vault, so a wrong rewrite here is a
silent corruption of content the wiki then serves.

Two properties are pinned, both of them things that failed.

`link_anchors()` (pass 2) rewrites PROSE, and everything that is not prose --
code, and the interior of a link that already exists -- is copied through byte
for byte. That is the converter side of the rule `markup._mask_code()` enforces
on the engine side (AGENTS.md, "The extractors must agree with the renderer
about code").

**Operand 2 of a SOURCE pipe link is the TARGET.** gollum writes
`[[Display|Target]]` and Obsidian writes `[[Target|Display]]`, so pass 1 has to
flip; it read operand 1 instead and then canonicalized it through the page
index, which is why the link resolved -- cleanly, to the wrong page -- and why
nothing reported it. 19 links across 6 pages of the live vault pointed at the
Korean twin of the page their own label named. `unresolved_links()` and
`ambiguous_targets()` are structurally blind to this (both halves name real
pages), so this file is where the property lives; see docs/SPEC.md §4.10 D6 for
why no engine-side check was added.

Loaded by path: `scripts/` is not a package and the module is normally run as a
script, so importing it any other way would be testing a copy of it.
"""

from __future__ import annotations

import importlib.util
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

TOOL = Path(__file__).resolve().parent.parent / "scripts" / "import-linkbrain-wiki" / "convert_wiki.py"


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

#: `build_page_index()`'s shape -- a GitHub-normalized key (`github_key()`:
#: hyphens and spaces interchangeable, case-folded) mapped to the real filename
#: stem -- for one ko/en twin pair. A twin pair is the only shape the operand
#: order can be wrong about INVISIBLY: both halves name a real page, so the link
#: resolves whichever operand is read as the target.
SOURCE_INDEX = {
    "job and task system": "Job-and-Task-System",
    "job and task system en": "Job-and-Task-System-en",
    "source code map": "Source-Code-Map",
    "source code map en": "Source-Code-Map-en",
}


def _one_link(cw: ModuleType, text: str) -> tuple[str, str]:
    """The single `[[...]]` in converter OUTPUT, as `(target, display)`.

    Split on operand 1 because the output is OBSIDIAN order -- the inverse of
    `source_link_parts()`, deliberately spelled out here rather than reusing it,
    so a test cannot pass by agreeing with the code under test about which
    operand is which.
    """
    (inner,) = cw.WIKILINK_RE.findall(text)
    target, _sep, display = inner.partition("|")
    return target, display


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


def test_operand_two_of_a_source_pipe_link_is_the_target(cw: ModuleType) -> None:
    """gollum-lib's `parse_page_link_tag` does `tag.split('|').map(&:strip)[0..1]`
    and then `return parts[1], parts[0]`: operand 2 is the page, operand 1 is
    the label, and a third field is discarded. The two-pipe case is why this is
    a named helper rather than a `partition()` call -- both partitions disagree
    with gollum there, in opposite directions.
    """
    assert cw.source_link_parts("Source Code Map|Source-Code-Map-en") == ("Source Code Map", "Source-Code-Map-en")
    assert cw.source_link_parts("Source-Code-Map") == ("", "Source-Code-Map")

    display, target = cw.source_link_parts("a|b|c")
    assert (display, target) == ("a", "b")
    assert target != "b|c", "partition() would hand back the whole rest of the tag"
    assert target != "c", "rpartition() would hand back the discarded third field"


def test_a_piped_link_keeps_the_page_the_source_pointed_at(cw: ModuleType) -> None:
    """The defect. The source's operand 2 is the page, so the converted link has
    to resolve to that page -- asserted by resolving the output through the same
    index the converter used, not by comparing strings.
    """
    out = cw.rewrite_links("[[Job and Task System|Job-and-Task-System-en]]", SOURCE_INDEX, Counter())

    target, _display = _one_link(cw, out)
    assert SOURCE_INDEX[cw.github_key(target)] == "Job-and-Task-System-en"


def test_the_display_half_survives_as_the_display_half(cw: ModuleType) -> None:
    """The label is the author's own wording and is never canonicalized. Running
    it through the index is what made this defect invisible: it turned
    `[[Source Code Map|Source-Code-Map-en]]` into
    `[[Source-Code-Map|Source-Code-Map-en]]`, two exact page stems and a shape
    no human writes, instead of a merely mislabelled link.
    """
    out = cw.rewrite_links("보라: [[Source Code Map|Source-Code-Map-en]] 를", SOURCE_INDEX, Counter())

    target, display = _one_link(cw, out)
    assert display == "Source Code Map", "copied through from operand 1, spaces and all"
    assert SOURCE_INDEX[cw.github_key(target)] == "Source-Code-Map-en"


def test_an_unpiped_link_is_still_just_canonicalized(cw: ModuleType) -> None:
    """The control. The flip must not invent a pipe the source did not have, in
    either direction: a link with no label stays a link with no label, and an
    empty operand 1 must not come out as a trailing `[[X|]]`.
    """
    assert cw.rewrite_links("[[Job and Task System]]", SOURCE_INDEX, Counter()) == "[[Job-and-Task-System]]"
    assert cw.rewrite_links("[[|Job and Task System]]", SOURCE_INDEX, Counter()) == "[[Job-and-Task-System]]"


def test_an_unresolvable_piped_link_is_flipped_rather_than_re_pointed(cw: ModuleType) -> None:
    """A source link whose operand 2 names no page was already broken and stays
    broken. It is still flipped, though: left in gollum order inside an Obsidian
    vault it would resolve by its LABEL and quietly deliver the reader to
    whatever that names, which is the same class of failure one page over.
    """
    out = cw.rewrite_links("[[Job and Task System|No-Such-Page]]", SOURCE_INDEX, Counter())

    target, display = _one_link(cw, out)
    assert cw.github_key(target) not in SOURCE_INDEX, "still broken, not re-pointed at the label's page"
    assert display == "Job and Task System"


def test_an_alias_is_never_harvested_from_the_display_half(
    cw: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`collect_aliases()` records the spellings the SOURCE used to LINK a page.
    Reading operand 1 filed LABELS as page spellings, so
    `[[Source Code Map|Source-Code-Map-en]]` recorded "Source Code Map" as an
    alias of the KOREAN page -- an alias minted from a label that named the
    English one. `wiki_data/linkbrain/Source-Code-Map.md` still carries it, and
    `resolve_target_path()` honours frontmatter aliases (docs/SPEC.md §8), so
    these are load-bearing and not decoration.

    Both files are needed, and they deliberately name DIFFERENT pages. A single
    file, or two files about the same page, makes the two readings produce the
    same dict -- each harvests the one spelling the other ignores -- and the
    test passes either way round. Here the harvested page itself says which
    operand was read.
    """
    (tmp_path / "Labelled.md").write_text("[[Source Code Map|Source-Code-Map-en]]\n", encoding="utf-8")
    (tmp_path / "Targeted.md").write_text("[[the job system|Job and Task System]]\n", encoding="utf-8")
    monkeypatch.setattr(cw, "SRC", tmp_path)

    aliases = cw.collect_aliases(SOURCE_INDEX)

    assert aliases == {"Job-and-Task-System": ["Job and Task System"]}
    assert "Source Code Map" not in str(aliases), "operand 1 is a label, not a spelling of the page"
    assert "the job system" not in str(aliases), "and neither is this one"
