"""Converts the linkBrain-server GitHub Wiki into Obsidian-style markdown.

What actually has to change, and why:

1. **Wikilink targets.** GitHub Wiki treats `-` and ` ` as the same character
   in a page name, so `[[System Overview]]` and `[[System-Overview]]` both
   open `System-Overview.md`, and the source uses both spellings freely.
   simplercs-wiki (like Obsidian) resolves by exact filename, so every link
   is rewritten to the spelling the file actually uses. Filenames themselves
   are left alone -- they are the page's identity, they are what AGENTS.md
   and the wiki's own prose refer to, and renaming them would be a second,
   unnecessary source of breakage.

   **And the operands are in the other order.** A gollum link is
   `[[Display|Target]]`; an Obsidian link is `[[Target|Display]]`. This pass
   read operand 1 as the target from its first version, through the three
   later rounds that edited this file, and the damage is not the broken link
   you would expect: operand 1 was CANONICALIZED through the page index, so
   it resolved -- cleanly, to the wrong page. Measured in the loaded vault:
   19 links across 6 English pages, every one of them with the `-en` page in
   operand 2, so a reader clicking a label reading `Source-Code-Map-en`
   landed on the Korean twin. A link that resolves perfectly to the wrong
   page is worse than a red one, because nothing reports it: both halves name
   real pages, so `unresolved_links()` calls the corpus clean and
   `ambiguous_targets()` sees nothing -- and `analyze_links.py`, the one
   report that exists to say what an import will break, read the same wrong
   operand and agreed. Rule 2 below had the order right from the first
   version; the two rules disagreed with each other in this one file the
   whole time. `source_link_parts()` is now the single reader for both.

2. **Markdown relative links** (`[text](Page-Name)`) become `[[Page-Name|text]]`.
   Only when the target resolves to a real page -- the corpus contains
   regex snippets like `[a-z0-9](-?[a-z0-9])` that look identical to a
   relative link and must not be touched.

3. **Banner blockquotes become callouts.** The source marks page status with
   a leading blockquote (`> **Tier: Decision.** ...`, `> Current-system
   page. ...`, `> ⚠️ ...`). Those are exactly what an Obsidian callout is
   for. Only explicitly recognized banner patterns are converted; the other
   ~170 blockquotes are ordinary emphasis and are left as blockquotes.
   Conversion is additive -- the marker line is inserted above the original
   block, whose lines are all preserved.

4. **YAML frontmatter + a tag line.** Frontmatter carries title/lang/source;
   the inline `#tag` line is what makes those tags visible and clickable on
   the rendered page (`render_page_html()` renders the YAML block itself as
   nothing). It is NOT what the tag index reads -- `markup.extract_tags()`
   merges the frontmatter `tags:` property with its body scan, so both halves
   file the page. Section tags are derived from Home.md's own table of
   contents rather than guessed, so a page is tagged with the section its
   authors filed it under.

Nothing else about the prose is touched, and CODE is not prose: a fenced block
and a backtick span are copied through byte for byte, which is what makes the
"mermaid blocks are left as-is" half of this sentence true. It was false for a
while, in both halves, and then false again in a third place a round later.
Pass 2's `link_anchors()` had no notion of block context, so a `§4` written
inside a ```mermaid fence was rewritten into `[[#4. Full Heading|§4]]` -- and
this wiki does not render mermaid as source, it ships `mermaid_init.js` and
renders the diagram (`render.py`'s `MERMAID_BLOCK_MARKER`), so the injected
markup came out as the visible label of a flowchart node, inert because
`markup._mask_code()` correctly refuses to treat anything in a fence as a link.
It shipped into 7 live vault pages. Fixing that left pass 1 untouched, and pass
1 has the same shape twice: `H1_RE` took a `# comment` inside a ```sh fence for
the page's H1 (title from a code comment, tag line spliced INTO the script) and
`build_heading_index()` indexed a `## 4.` shown inside a ```markdown fence, so
rule 3's "the page owns that heading" guard passed on a heading the renderer
mints no id for. Both are fixed by the one `_fenced_line_flags()` every pass
now shares -- separate notions of "inside code" are what let the second defect
survive the fix for the first.

Usage:  python convert_wiki.py <source-wiki-checkout> <output-dir>
"""

import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

#: The linkBrain-server GitHub Wiki checkout to read. Assigned from argv in
#: main(); a module global because every pass below reads from it and
#: threading it through each helper would add a parameter that never varies
#: within a run.
SRC = Path()

WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")
MD_LINK_RE = re.compile(r"(?<!\!)\[([^\]\[]+)\]\(([^)\s]+)\)")
# `[ \t]*$`, not `\s*$`: `\s` includes newlines and the quantifier is greedy,
# so the loose version swallowed the blank line after the heading and the tag
# line got inserted one line too low.
H1_RE = re.compile(r"^#[ \t]+(.+?)[ \t]*$", re.M)

# The converter has to agree with the renderer about code, for the same reason
# `markup._mask_code()` exists on the engine side (AGENTS.md, "The extractors
# must agree with the renderer about code"). A CommonMark fence: up to three
# spaces of indent, then three or more backticks or tildes; the closing fence is
# the same character, at least as long, and carries no info string.
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _fenced_line_flags(lines: list[str]) -> list[bool]:
    """`True` for every line inside a fenced code block, fence markers included.

    ONE implementation, deliberately, used by every pass that has an opinion
    about `#` at the start of a line. Both passes had already been bitten by
    a `#` inside a fence, a round apart and in the same shape -- pass 2's
    `link_anchors()` rewrote a `§4` inside a ```mermaid block (it shipped into
    7 live vault pages), and pass 1's `H1_RE`/`_HEADING_RE` are plain `re.M`
    patterns that happily match a `# comment` line in a ```sh block. Having the
    two passes carry separate notions of "inside code" is what let the second
    survive the fix for the first, so they share this one.
    """
    flags: list[bool] = []
    fence = ""
    for line in lines:
        opening = _FENCE_RE.match(line)
        if fence:
            flags.append(True)
            # A closing fence is the same character, at least as long, and has
            # nothing after it.
            if (
                opening
                and opening.group(1)[0] == fence[0]
                and len(opening.group(1)) >= len(fence)
                and not opening.group(2).strip()
            ):
                fence = ""
            continue
        if opening:
            fence = opening.group(1)
            flags.append(True)
            continue
        flags.append(False)
    return flags


# Pages Home.md does not file under a content section: the index itself, the
# changelog, and the GitHub-wiki nav/feedback stubs.
META_PAGES = {"Home", "Home-en", "_Sidebar", "Feedback", "Wiki-Log", "Wiki-Log-en"}

# Section heading in Home.md -> tag suffix. Keyed on the Korean Home.md,
# which is the fuller of the two indexes.
SECTION_TAGS = {
    "Direction": "direction",
    "Decisions — 왜 그렇게 정했는가": "decision",
    "팀 작업 방식": "team",
    "Core Architecture": "architecture",
    "AI / Agent": "agent",
    "LLM · Ops · 평가": "ops",
    "Insights / External References": "insight",
    "MCP": "mcp",
    "RAG / Document Processing": "rag",
    "Jobs / Operations": "jobs",
    "개발 도구 / 에이전트 정의": "tools",
}

# (regex against a blockquote's first line, callout type, callout title).
# Ordered: first match wins.
CALLOUT_RULES = [
    (re.compile(r"^\*\*Tier: Decision\.\*\*"), "abstract", "Tier: Decision — 갱신하지 않는 기록"),
    (re.compile(r"^#*\s*⚠️"), "warning", "주의"),
    (re.compile(r"^\*\*Status: Proposed / Not Yet Implemented\*\*"), "todo", "Proposed / not yet implemented"),
    (re.compile(r"^\*\*상태: 제안/미구현\*\*"), "todo", "제안 / 미구현"),
    (re.compile(r"^상태: 외부 인사이트"), "example", "외부 인사이트 — 현재 구현 스펙 아님"),
    (
        re.compile(r"^This section compares external frameworks"),
        "example",
        "External reference — not linkBrain behaviour",
    ),
    (re.compile(r"^이 절은 외부 프레임워크 비교"), "example", "외부 프레임워크 비교 — linkBrain 동작 아님"),
    (re.compile(r"^Current-system(\s+page)?[.．]"), "info", "Current-system page"),
    (re.compile(r"^Status: \*\*Living index\*\*"), "info", "Living index"),
    (re.compile(r"^A data observation, not code"), "note", "Data observation — drifts over time"),
    (re.compile(r"^코드가 아니라 데이터 관찰이므로"), "note", "데이터 관찰 — 시간에 따라 변함"),
]


def github_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.replace("-", " ").strip().casefold())


def build_page_index() -> dict[str, str]:
    index: dict[str, str] = {}
    for p in sorted(SRC.glob("*.md")):
        index[github_key(p.stem)] = p.stem
    return index


def source_link_parts(inner: str) -> tuple[str, str]:
    """Splits the inside of a SOURCE `[[...]]` into `(display, target)`.

    **gollum puts the target SECOND.** gollum-lib's `parse_page_link_tag` does
    `parts = tag.split('|').map(&:strip)[0..1]` and then `return parts[1],
    parts[0]` -- operand 2 is the page, operand 1 is the label, and a third
    field is discarded. Obsidian is the other way round (`[[Target|Display]]`),
    which is why rule 2 above already flips the markdown-link case and why the
    `[[...]]` case has to flip too.

    Neither `partition("|")` nor `rpartition("|")`: both disagree with gollum
    the moment a tag has more than one pipe -- `partition` would hand back
    `"b|c"` as the target of `[[a|b|c]]` and `rpartition` would pick `c`, where
    gollum takes `b` and throws `c` away. `split("|")` field [1] is the only
    reading that matches.

    SOURCE only. Pass 2 (`link_anchors()` and friends) reads pass 1's OWN
    output, which is already in Obsidian order -- routing that through here
    would flip every link a second time and undo this.
    """
    parts = [part.strip() for part in inner.split("|")]
    if len(parts) == 1:
        return "", parts[0]
    return parts[0], parts[1]


def parse_section_tags(index: dict[str, str]) -> dict[str, str]:
    """Reads Home.md's tables and maps each page stem to its section tag."""
    tags: dict[str, str] = {}
    home = (SRC / "Home.md").read_text(encoding="utf-8")
    current: str | None = None
    for line in home.splitlines():
        heading = re.match(r"^#{2,3}\s+(.+?)\s*$", line)
        if heading:
            current = SECTION_TAGS.get(heading.group(1).strip())
            continue
        if not current:
            continue
        for raw in WIKILINK_RE.findall(line):
            stem = index.get(github_key(source_link_parts(raw)[1]))
            if stem:
                tags.setdefault(stem, current)
                # An English twin inherits its Korean page's section.
                twin = index.get(github_key(f"{stem}-en"))
                if twin:
                    tags.setdefault(twin, current)
    return tags


def rewrite_links(text: str, index: dict[str, str], stats: Counter) -> str:
    def wikilink(m: re.Match) -> str:
        display, target = source_link_parts(m.group(1))
        stem = index.get(github_key(target))
        if not stem:
            stats["wikilink_unresolved"] += 1
            # Still flipped: a gollum-ordered link left in an Obsidian vault
            # could resolve by its DISPLAY half and send the reader there.
            return f"[[{target}|{display}]]" if display else m.group(0)
        if stem != target:
            stats["wikilink_rewritten"] += 1
        if not display:
            return f"[[{stem}]]"
        # The display half is NEVER canonicalized. It is the author's own
        # wording, and canonicalizing it is exactly what turned this defect
        # into `[[Korean-Page|English-Page]]` -- a shape no human writes --
        # instead of leaving a merely mislabelled link. Measured: the source's
        # `[[Source Code Map|Source-Code-Map-en]]` became
        # `[[Source-Code-Map|Source-Code-Map-en]]`, which sends a reader
        # clicking an `-en` label to the Korean twin.
        stats["wikilink_pipe_flipped"] += 1
        return f"[[{stem}|{display}]]"

    def mdlink(m: re.Match) -> str:
        label, target = m.group(1), m.group(2)
        if "://" in target or target.startswith(("#", "/", ".", "mailto:")):
            return m.group(0)
        stem = index.get(github_key(target))
        if not stem:
            return m.group(0)  # not a page reference (e.g. a regex snippet)
        stats["mdlink_converted"] += 1
        return f"[[{stem}|{label}]]" if label != stem else f"[[{stem}]]"

    return MD_LINK_RE.sub(mdlink, WIKILINK_RE.sub(wikilink, text))


def convert_callouts(text: str, stats: Counter) -> str:
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        if not lines[i].startswith(">"):
            out.append(lines[i])
            i += 1
            continue
        start = i
        while i < len(lines) and lines[i].startswith(">"):
            i += 1
        block = lines[start:i]
        head = block[0].lstrip("> ").strip()
        # Already a callout (the source has none today, but stay idempotent).
        if head.startswith("[!"):
            out.extend(block)
            continue
        for pattern, kind, title in CALLOUT_RULES:
            if pattern.search(head):
                out.append(f"> [!{kind}] {title}")
                out.extend(block)
                stats[f"callout_{kind}"] += 1
                break
        else:
            out.extend(block)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def yaml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


# -- second pass: section/record anchors, foldable banners, stub links --------
#
# Everything below runs over the ALREADY-CONVERTED corpus, because it needs
# canonical page stems (pass 1 rewrote every link spelling) and a heading index
# built across all pages at once.

_HEADING_RE = re.compile(r"^(#{2,4})\s+(.+?)\s*$", re.M)
# Leading number token of a heading: "D10.", "9-5.", "4.1", "3."
_HEAD_NUM_RE = re.compile(r"^(D[0-9]+|[0-9]+(?:[.\-][0-9]+)*)[.)]?\s")
_LINK_RE = re.compile(r"\[\[([^\]|#]+?)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
_REF_RE = re.compile(r"§[0-9][0-9.\-]*|\bD[0-9]+\b")
# A summary/index row: a list item or table cell whose first element is a page
# link. Used only when the line carries exactly ONE link.
_SUMMARY_LINE_RE = re.compile(r"^\s*(?:[-*]|\|)\s*\[\[")
# A backtick code span: N backticks, the shortest run of text with no run of N
# backticks in it, N backticks.
_CODE_SPAN_RE = re.compile(r"(`+)(?:(?!\1).)+?\1")
# re.M matters: these rows sit mid-document, so without it `^` would only ever
# match at the very start of the file and the substitution silently does
# nothing (it did, on the first run).
_UNWRITTEN_RE = re.compile(r"^(\|\s*)([^|]+?)(\s*\((?:\*미작성\*|\*not written yet\*)\)\s*\|)", re.M)


def _anchor_key(token: str) -> str:
    return unicodedata.normalize("NFC", token.lstrip("§").rstrip(".)"))


def build_heading_index(pages: dict[str, str]) -> dict[str, dict[str, str]]:
    """stem -> {number key -> full heading text} for [[Page#Heading]] anchors.

    Fenced blocks are not headings. This ran `_HEADING_RE.findall()` over the
    whole page with no block context, so a `## 4. ...` shown as an EXAMPLE
    inside a ```markdown fence entered the index -- and rule 3 of
    `link_anchors()` ("the page actually owns a heading with that number") then
    passed on a heading the renderer mints no id for, turning correct prose
    into an anchor that points at nothing. Measured before the fix: a page
    whose only `## 4.` sat in a fence got `Below, [[#4. Not a real heading|§4]]
    explains the rollback.`, rendering `href="#4-not-a-real-heading"` against a
    document whose only id was `runbook`.
    """
    index: dict[str, dict[str, str]] = {}
    for stem, text in pages.items():
        found: dict[str, str] = {}
        lines = text.splitlines()
        for line, in_fence in zip(lines, _fenced_line_flags(lines), strict=True):
            if in_fence:
                continue
            heading = _HEADING_RE.match(line)
            if not heading:
                continue
            title = heading.group(2)
            m = _HEAD_NUM_RE.match(title)
            if m:
                found.setdefault(_anchor_key(m.group(1)), title)
        index[stem] = found
    return index


def link_anchors(text: str, stem: str, headings: dict[str, dict[str, str]], stats: Counter) -> str:
    """Turns `[[Page]] §4.1` / `[[Page]] D10` into `[[Page#Full Heading|§4.1]]`.

    Three binding rules, all deliberately narrow, because the corpus mixes
    cross-page and self-page references in identical sentence shapes ("위
    [[Project-Goal]]과 달리, 아래 §3에서 다룬다" -- that §3 is this page's own).
    A missed conversion leaves the prose exactly as it is; a wrong one is a
    link that lies, so only shapes with an unambiguous owner are converted:

      1. ADJACENT -- the reference sits right after a page link, separated by
         nothing but whitespace or a Korean particle.
      2. SUMMARY ROW -- a list item / table cell that starts with a page link
         and contains exactly one link, e.g.
         `- [[Decision-Tenancy-Design]] — D3(...) · D4(...) · D6(...)`.
         Every reference on such a row belongs to the row's subject.
      3. SAME PAGE -- a reference with NO page link anywhere earlier on the
         line, on a page that actually owns a heading with that number. Those
         two conditions are the whole guard: "아래 §3에서 다룬다" has no other
         candidate owner, and a §4 on a page with no section 4 stays prose
         (`_link_refs_in_line`, RULE 3).

    All three ask what came BEFORE a reference, so none of them can see a
    reference that is INSIDE something. Two places are therefore not candidates
    at all, ahead of the rules: a fenced block or backtick span (this loop skips
    fences via `_fenced_line_flags`; `_link_refs_in_line` skips spans) and the
    interior of an existing wikilink. Both are described where they are
    enforced.

    Rule 3 emits the same-note form, `[[#Full Heading|§3]]`, which this wiki
    renders as an in-page anchor (`<a class="wikilink" href="#full-heading">`;
    tests/test_render.py pins it) -- NOT `[[ThisPage#Heading]]`, which would
    make every page link to itself and pollute its own backlinks.

    (Round 47: this docstring said there were two rules and that self-page
    references were out of scope because the wiki renders `[[#...]]` as
    literal text. Both halves were false -- rule 3 is right below, and the
    same-note form resolves against the page's own heading ids; measured.)
    """
    out_lines = []
    lines = text.splitlines()
    for line, in_fence in zip(lines, _fenced_line_flags(lines), strict=True):
        # No early-exit when the line has no link: a line with none at all is
        # precisely the same-page-reference shape rule 3 handles.
        if not in_fence and _REF_RE.search(line):
            line = _link_refs_in_line(line, stem, headings, stats)  # noqa: PLW2901
        out_lines.append(line)
    return "\n".join(out_lines) + ("\n" if text.endswith("\n") else "")


def _owner_for_ref(
    line: str,
    preceding: list[re.Match],
    summary_owner: str | None,
    start: int,
) -> str | None:
    """Which page a reference belongs to, or None when that is ambiguous."""
    gap = line[preceding[-1].end() : start]
    if len(gap) <= 4 and not gap.strip(" \t의·,—-~"):
        return preceding[-1].group(1).strip()
    return summary_owner


def _link_refs_in_line(line: str, stem: str, headings: dict[str, dict[str, str]], stats: Counter) -> str:
    """One line's worth of `link_anchors`.

    A separate function, not a closure inside the loop: the substitution
    callback captures per-line values, and defining it in the loop body makes
    it close over the loop variable instead (ruff B023) -- correct today only
    because the callback happens to be consumed in the same iteration.
    """
    links = list(_LINK_RE.finditer(line))
    summary_owner = links[0].group(1).strip() if (len(links) == 1 and _SUMMARY_LINE_RE.match(line)) else None
    # Two spans a reference must be left exactly as it is inside. Both are the
    # same shape of bug -- the classifier below asks only what came BEFORE a
    # reference, and a reference INSIDE something has nothing before it:
    #
    #   a code span. `` `§3` `` is code in the renderer, so rewriting it injects
    #   wikilink markup as visible text into a link that cannot resolve.
    #   a wikilink. `[[Other-Page|D10]]` and `[[D10-Something]]` both contain a
    #   `_REF_RE` match (`-` is a word boundary, so `\bD[0-9]+\b` fires on the
    #   stem too), and no link ENDS before it, so `preceding` came out empty and
    #   the same-page branch spliced a second wikilink into the middle of the
    #   first: `[[Other-Page|[[#D10. …|D10]]]]`. mistune resolves the inner
    #   brackets and the outer link is destroyed.
    code_spans = [m.span() for m in _CODE_SPAN_RE.finditer(line)]
    link_spans = [m.span() for m in links]

    def replace(m: re.Match) -> str:
        ref = m.group(0)
        if any(start <= m.start() < end for start, end in code_spans):
            stats["anchor_skip_code_span"] += 1
            return ref
        if any(start <= m.start() < end for start, end in link_spans):
            stats["anchor_skip_inside_link"] += 1
            return ref
        preceding = [x for x in links if x.end() <= m.start()]
        if not preceding:
            # RULE 3 -- same-page reference. Applied ONLY when there is no page
            # link earlier on the line at all, which is the clean "아래 §3에서
            # 다룬다" / "(D10)" shape. The ambiguous case (a link somewhere
            # earlier on the line, reference far from it) is deliberately NOT
            # offered this fallback: that is exactly where a §N can belong to
            # either the named page or this one, and guessing "this one" would
            # be as wrong as guessing the other.
            #
            # Requires the current page to actually own a heading with that
            # number, so a §4 on a page with no section 4 stays prose.
            own = headings.get(stem, {}).get(_anchor_key(ref))
            if own:
                stats["anchor_linked_self"] += 1
                return f"[[#{own}|{ref}]]"
            stats["anchor_skip_self_no_heading"] += 1
            return ref
        owner = _owner_for_ref(line, preceding, summary_owner, m.start())
        if owner is None:
            stats["anchor_skip_ambiguous"] += 1
            return ref
        if owner == stem:
            stats["anchor_skip_self_page"] += 1
            return ref
        heading = headings.get(owner, {}).get(_anchor_key(ref))
        if not heading:
            stats["anchor_skip_no_heading"] += 1
            return ref
        stats["anchor_linked"] += 1
        return f"[[{owner}#{heading}|{ref}]]"

    return _REF_RE.sub(replace, line)


def fold_decision_banners(text: str, stats: Counter) -> str:
    """Collapses the repeated `Tier: Decision` banner by default.

    It is identical on every Decision page and several paragraphs long; a
    reader who has seen it once does not need it expanded on the next nine.
    `[!type]-` is Obsidian's default-closed callout, which this wiki renders
    as a native `<details>` -- no JS, and the text stays in the DOM for
    search and screen readers.
    """
    folded = text.replace("> [!abstract] Tier: Decision", "> [!abstract]- Tier: Decision")
    if folded != text:
        stats["callout_folded"] += 1
    return folded


def link_unwritten_stubs(text: str, stats: Counter) -> str:
    """Turns Home's `| HITL and Sandbox (*미작성*) |` rows into real wikilinks.

    An unresolved link is a feature in both Obsidian and this wiki, not an
    error: it renders in the "not created yet" style and its href is the
    create-this-page editor. That turns the index's own TODO list from flat
    prose into something a reader can act on, which is what the marker was
    trying to say in the first place.
    """

    def replace(m: re.Match) -> str:
        stats["stub_linked"] += 1
        return f"{m.group(1)}[[{m.group(2).strip()}]]{m.group(3)}"

    return _UNWRITTEN_RE.sub(replace, text)


def collect_aliases(index: dict[str, str]) -> dict[str, list[str]]:
    """Every spelling the SOURCE actually used to link a page, minus the
    canonical one.

    GitHub Wiki treats `-` and ` ` as the same character, so the authors wrote
    `[[System Overview]]` and `[[System-Overview]]` interchangeably. Pass 1
    rewrites those to the filename because THIS wiki resolves by exact
    filename -- but that quietly discards the authors' own spellings.
    Recording them as Obsidian `aliases:` keeps them working for anyone who
    opens this folder as an Obsidian vault, and documents the equivalence
    rather than erasing it. (This wiki resolves them too, as of 2026-08-14:
    `resolve_target_path()` falls back to a frontmatter alias index after
    filename and path-suffix matching -- docs/SPEC.md §8 -- and page render,
    `GET /pages/{path}`'s `links` field and `check_links` all supply it. So
    these blocks are load-bearing HERE, not only in Obsidian: drop them and
    every link written in the authors' own spelling goes back to being a red
    link. This parenthetical said the opposite until round 47.)

    Derived from real usage rather than generated by de-hyphenating every
    stem, so a page nobody ever linked with spaces gets no invented alias.
    """
    found: dict[str, set[str]] = {}
    for path in sorted(SRC.glob("*.md")):
        for raw in WIKILINK_RE.findall(path.read_text(encoding="utf-8")):
            # Operand 2, the TARGET (`source_link_parts()`). Harvesting operand
            # 1 collected DISPLAY LABELS as if they were page spellings, so
            # `[[Source Code Map|Source-Code-Map-en]]` filed "Source Code Map"
            # as an alias of the KOREAN page -- an alias minted from a label
            # that was pointing somewhere else entirely.
            spelling = source_link_parts(raw)[1]
            stem = index.get(github_key(spelling))
            if stem and spelling != stem:
                found.setdefault(stem, set()).add(spelling)
    return {stem: sorted(spellings) for stem, spellings in found.items()}


def build_page(
    path: Path,
    index: dict[str, str],
    section_tags: dict[str, str],
    aliases: dict[str, list[str]],
    stats: Counter,
) -> tuple[str, str]:
    raw = path.read_text(encoding="utf-8")
    stem = path.stem
    is_en = stem.endswith("-en")
    lang = "en" if is_en else "ko"

    body = rewrite_links(raw, index, stats)
    body = convert_callouts(body, stats)

    # The page's H1, found ONCE and outside code. `H1_RE.search(body)` and the
    # `next(... if H1_RE.match(line))` below used to ask the same question
    # twice, and both asked it of the raw text: a `# Deploy the thing` comment
    # inside a ```sh fence became the frontmatter `title:` AND the anchor the
    # tag line was spliced under, so three lines were inserted into the middle
    # of a shell script. Measured before the fix, on a page with no H1 of its
    # own -- normal for a GitHub Wiki page, whose title is its filename.
    h1_index: int | None = None
    h1_title = ""
    body_lines = body.splitlines()
    for i, (line, in_fence) in enumerate(zip(body_lines, _fenced_line_flags(body_lines), strict=True)):
        if in_fence:
            continue
        found = H1_RE.match(line)
        if found:
            h1_index, h1_title = i, found.group(1).strip()
            break
    title = h1_title if h1_index is not None else stem.replace("-", " ")

    section = section_tags.get(stem) or section_tags.get(stem[:-3] if is_en else stem)
    if not section and stem in META_PAGES:
        section = "meta"
    tags = ["linkbrain", f"linkbrain/{lang}"]
    if section:
        tags.append(f"linkbrain/{section}")
    else:
        stats["no_section_tag"] += 1

    alias_block = ""
    if aliases.get(stem):
        alias_block = "aliases:\n" + "".join(f'  - "{yaml_escape(a)}"\n' for a in aliases[stem])
        stats["pages_with_aliases"] += 1

    frontmatter = (
        "---\n"
        f'title: "{yaml_escape(title)}"\n'
        f"lang: {lang}\n"
        f'source: "linkBrain-server.wiki/{path.name}"\n'
        + alias_block
        + "tags:\n"
        + "".join(f"  - {t}\n" for t in tags)
        + "---\n\n"
    )

    # The inline tag line is what makes the tags VISIBLE and clickable on the
    # rendered page: `render_page_html()` turns a body `#tag` into
    # `<a href="/tags/...">` and renders nothing at all for the YAML block
    # above (measured -- frontmatter-only gives zero `/tags/` hrefs, the inline
    # line gives one per tag). It is NOT what the tag INDEX reads, which this
    # comment and the module docstring both claimed until round 51:
    # `markup.extract_tags()` merges the frontmatter `tags:` property with the
    # body scan (its own first sentence says so), and `tag_view` and
    # `get_link_graph()`'s `page_tags` consume that merge. So a page whose tag
    # line went missing would still be filed under every one of its tags --
    # which is exactly why the H1-in-a-fence defect above was invisible.
    #
    # Placed directly under the H1, on its own line, with a blank line on
    # either side so it never runs into the prose that follows.
    tag_line = " ".join(f"#{t}" for t in tags)
    lines = body_lines
    if h1_index is not None:
        rest = lines[h1_index + 1 :]
        while rest and not rest[0].strip():
            rest.pop(0)
        lines = lines[: h1_index + 1] + ["", tag_line, ""] + rest
    else:
        lines = [tag_line, ""] + lines
        stats["no_h1"] += 1
    body = "\n".join(lines) + "\n"

    out_dir = "linkbrain/en" if is_en else "linkbrain"
    return f"{out_dir}/{stem}.md", frontmatter + body


def main() -> int:
    global SRC  # noqa: PLW0603 -- set once, from argv, before anything reads it
    SRC = Path(sys.argv[1])
    out_root = Path(sys.argv[2])
    if not (SRC / "Home.md").is_file():
        raise SystemExit(f"{SRC} does not look like the linkBrain-server wiki checkout (no Home.md)")
    index = build_page_index()
    section_tags = parse_section_tags(index)
    aliases = collect_aliases(index)
    stats: Counter = Counter()

    # Pass 1: per-file conversion.
    written: dict[str, Path] = {}
    for path in sorted(SRC.glob("*.md")):
        rel, content = build_page(path, index, section_tags, aliases, stats)
        dest = out_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        written[path.stem] = dest

    # Pass 2: everything that needs the whole corpus at once (a heading index
    # spanning every page) or canonical link spellings (which pass 1 produced).
    bodies = {stem: dest.read_text(encoding="utf-8") for stem, dest in written.items()}
    headings = build_heading_index(bodies)
    for stem, dest in written.items():
        text = link_anchors(bodies[stem], stem, headings, stats)
        text = fold_decision_banners(text, stats)
        text = link_unwritten_stubs(text, stats)
        dest.write_text(text, encoding="utf-8")

    print(f"pages written: {len(written)}  -> {out_root}")
    print(f"  section tags resolved from Home.md: {len(section_tags)} pages")
    for key in sorted(stats):
        print(f"  {key}: {stats[key]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
