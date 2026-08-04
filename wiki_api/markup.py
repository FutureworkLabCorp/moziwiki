"""Obsidian-flavored markdown pieces that are safe to handle as raw-text
transforms: YAML frontmatter, and a standalone `[[...]]`/`#tag` extractor
used for backlinks and `PageRead.links`.

Design note: wikilinks/embeds/tags/comments are rendered via mistune
*inline plugins* (see `obsidian_inline.py`), not via regex substitution over
raw markdown text. A raw-text regex pass would also rewrite `[[not a link]]`
sitting inside a fenced code block, since it runs before mistune knows what
a code block even is — that's a correctness bug, not a style choice.

`extract_wikilinks`/`extract_tags` below ARE plain regex passes over raw
text, and that's fine here specifically because they don't feed HTML output:
they're only used to compute backlinks and the `links` field (§4.1/§4.3 of
docs/POC_SPEC.md — deliberately on-the-fly, no persisted index). An
occasional false positive from text that happens to look like `[[...]]`
inside a code fence is a minor data-quality nit there, not a rendering bug.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import yaml

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(?P<yaml>.*?)\r?\n(?:---|\.\.\.)[ \t]*\r?\n?", re.DOTALL)

_WIKILINK_RE = re.compile(
    r"(?P<embed>!)?\[\[(?P<target>[^\]|#]+)(?:#(?P<heading>[^\]|]+))?(?:\|(?P<display>[^\]]+))?\]\]",
)

# Requires the '#' to not be preceded by a non-space character (so "C#" or a
# URL fragment doesn't count) and to be followed by at least one tag
# character. ATX headings ("# Heading") are stripped out at the markdown
# *block* level before inline text is ever scanned for tags, so they don't
# need special-casing here.
_TAG_RE = re.compile(r"(?<!\S)#(?P<tag>[A-Za-z][\w/-]*)")


def split_frontmatter(content: str) -> tuple[dict, str]:
    """Splits a leading YAML frontmatter block (`---\\n...\\n---\\n`) off `content`.

    Returns `({}, content)` unchanged if there's no frontmatter block, or if
    the block doesn't parse as a YAML mapping — a bare leading `---` is also
    valid CommonMark (a thematic break / setext heading underline), so we
    only treat it as frontmatter if it both closes with a second `---`/`...`
    marker *and* parses as a dict.
    """
    m = _FRONTMATTER_RE.match(content)
    if not m:
        return {}, content
    try:
        meta = yaml.safe_load(m.group("yaml"))
    except yaml.YAMLError:
        return {}, content
    if not isinstance(meta, dict):
        return {}, content
    return meta, content[m.end() :]


@dataclass(frozen=True)
class WikiLink:
    target: str
    heading: str | None
    display: str | None
    is_embed: bool


def extract_wikilinks(content: str) -> list[WikiLink]:
    """Best-effort `[[...]]` / `![[...]]` extraction from raw markdown text."""
    links = []
    for m in _WIKILINK_RE.finditer(content):
        links.append(
            WikiLink(
                target=m.group("target").strip(),
                heading=(m.group("heading") or "").strip() or None,
                display=(m.group("display") or "").strip() or None,
                is_embed=m.group("embed") is not None,
            ),
        )
    return links


def extract_tags(content: str) -> set[str]:
    """Best-effort `#tag` extraction from raw markdown text."""
    return {m.group("tag") for m in _TAG_RE.finditer(content)}


def resolve_target_path(target: str, known_paths: list[str]) -> str | None:
    """Resolves a wikilink target (a bare page name, no folder) to a real page path.

    Obsidian resolves `[[Page Name]]` by filename, searching the whole
    vault. Ties (the same filename in more than one folder) resolve to
    whichever match sorts first — deterministic, but arbitrary; see the
    open decision in docs/POC_SPEC.md §8 pending GPC-185. Returns None if
    nothing matches.
    """
    target = target.strip()
    if not target:
        return None
    filename = target if target.endswith(".md") else f"{target}.md"
    candidates = [p for p in known_paths if p == filename or p.rsplit("/", 1)[-1] == filename]
    return min(candidates) if candidates else None
