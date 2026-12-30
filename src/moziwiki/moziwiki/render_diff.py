"""Marks what changed between two versions inside the rendered page.

It compares the two versions' HTML, not their markdown: a marker written into
the source breaks the table row or link it lands in. The new page's HTML comes
out whole, with `data-diff` attributes and elements added and the old page's
removed text put in. Every byte of markup is one `render.py` already escaped.

Both inputs must come from `render_page_html()`: the patterns below know the
elements it writes, and are no general HTML parser.
"""

import re
from collections.abc import Iterator
from difflib import Match, SequenceMatcher
from itertools import accumulate
from typing import NamedTuple

#: A block compared as one unit. These never nest in themselves.
_LEAF = r'<pre\b.*?</pre>|<div class="math">.*?</div>|<tr>.*?</tr>|<p\b.*?</p>|<h[1-6]\b.*?</h[1-6]>|<hr\b[^>]*>'
#: A container's opening or closing tag. What stands between two of these and is
#: no leaf is running text, such as a tight list item's.
_BOX = r"</?(?:ul|ol|li|table|thead|tbody|blockquote|div|details|summary|section)\b[^>]*>"
_CHUNK_RE = re.compile(f"{_LEAF}|{_BOX}", re.DOTALL)
_BOX_RE = re.compile(_BOX)
_CELL_RE = re.compile(r"(<t[dh]\b[^>]*>)(.*?)(</t[dh]>)", re.DOTALL)
#: An element that changes as a whole. A link does, so that a new address under
#: the same text still shows.
_ATOM = r'<span class="math">.*?</span>|<(?P<atom>a|video|audio|object|iframe)\b.*?</(?P=atom)>|<(?:img|input)\b[^>]*>'
_WORD = r"<[^>]*>|&#?\w+;|\w+|\s+|."
_TEXT_WORD_RE = re.compile(rf"{_ATOM}|<code>.*?</code>|{_WORD}", re.DOTALL)
_CODE_WORD_RE = re.compile(_WORD, re.DOTALL)
_TAG_RE = re.compile(r"<(?!img\b|input\b)[^>]*>")
_ID_RE = re.compile(r'(<[^>]*?) id="[^"]*"')

#: Below this share of common words, two blocks are a removal and an addition:
#: interleaving them would read as neither.
_SIMILAR = 0.5
#: How far to look through what was removed for what a new block was made from.
_LOOKAHEAD = 40
#: How far to move a removed run in search of whole elements.
_MAX_SHIFT = 8
#: Limits that keep a hostile or enormous page from holding a worker. Past the
#: work limit the rest counts as changed; past the size limit there is no diff.
_MAX_WORK = 10_000_000
MAX_HTML_LENGTH = 2_000_000


class RenderedDiff(NamedTuple):
    html: str
    #: Share of the page's blocks that changed. An edited block counts for the
    #: share of its words that did.
    changed: float


class _Matcher(SequenceMatcher):
    """Takes what it walks out of the differ's work, and finds no more without any.

    `SequenceMatcher` walks what is left again after each match, so its cost
    cannot be told from the input: scattered matches make it quadratic.
    """

    # Set by `SequenceMatcher`; its type stub leaves them out.
    a: list[str]
    b2j: dict[str, list[int]]

    def __init__(self, differ: "_Differ", a: list[str], b: list[str]) -> None:
        # Left on its own it ignores common words from 200 up, and then finds
        # nothing to line up in a table of numbers.
        super().__init__(None, a, b, autojunk=len(b) > 1000)
        self._differ = differ
        self._walked = [0, *accumulate(1 + len(self.b2j.get(item, ())) for item in a)]

    def find_longest_match(self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None) -> Match:
        end = len(self.a) if ahi is None else ahi
        if not self._differ.spend(self._walked[end] - self._walked[alo]):
            return Match(alo, blo, 0)
        return super().find_longest_match(alo, ahi, blo, bhi)


class _Differ:
    def __init__(self) -> None:
        self.work = _MAX_WORK

    def spend(self, cost: int) -> bool:
        if cost > self.work:
            return False
        self.work -= cost
        return True

    def opcodes(self, a: list[str], b: list[str]) -> Iterator[tuple[bool, list[int]]]:
        """`(equal, [a_start, a_end, b_start, b_end])` over both lists."""
        head = 0
        while head < min(len(a), len(b)) and a[head] == b[head]:
            head += 1
        tail = 0
        while tail < min(len(a), len(b)) - head and a[-1 - tail] == b[-1 - tail]:
            tail += 1
        yield True, [0, head, 0, head]
        mid_a, mid_b = a[head : len(a) - tail], b[head : len(b) - tail]
        for op, *span in _Matcher(self, mid_a, mid_b).get_opcodes():
            yield op == "equal", [head + n for n in span]
        yield True, [len(a) - tail, len(a), len(b) - tail, len(b)]

    def similarity(self, a: list[str], b: list[str]) -> float:
        """The share of words in common, or 0 when that is too little to matter."""
        if not self.spend(len(a) + len(b)):
            return 0
        matcher = _Matcher(self, a, b)
        # The two quick ones are upper bounds, and cheap.
        if min(matcher.real_quick_ratio(), matcher.quick_ratio()) < _SIMILAR:
            return 0
        ratio = matcher.ratio()
        return ratio if ratio >= _SIMILAR else 0

    def words(self, old: str, new: str, *, code: bool = False) -> str:
        """`new` with its added words marked and `old`'s removed ones put in."""
        word_re = _CODE_WORD_RE if code else _TEXT_WORD_RE
        a, b = ([m[0] for m in word_re.finditer(html)] for html in (old, new))
        # Tags are kept from `new` and compared nowhere, so bold text that lost
        # its bold still lines up. Each travels in front of the word after it.
        a = [w for w in a if not _TAG_RE.fullmatch(w)]
        b, tags = _lift_tags(b)
        spans: list[tuple[bool, list[int]]] = []
        kept = 0
        for equal, span in self.opcodes(a, b):
            text = "".join(b[span[2] : span[3]])
            if equal and (text.strip() or code):
                kept += span[3] - span[2]
                spans.append((True, span))
            elif span[0] < span[1] or span[2] < span[3]:
                # A lone space between two edited words joins them into one edit.
                if spans and not spans[-1][0]:
                    spans[-1][1][1], spans[-1][1][3] = span[1], span[3]
                else:
                    spans.append((False, span))
        if kept * 3 < len(b) and a and b:
            spans = [(False, [0, len(a), 0, len(b)])]
        out = []
        for equal, (a1, a2, b1, b2) in spans:
            if equal:
                out += [tags[i] + b[i] for i in range(b1, b2)]
                continue
            out.append(_wrap("del", _without_ids("".join(a[a1:a2])), code))
            run = ""
            for i in range(b1, b2):
                if tags[i]:
                    out += [_wrap("ins", run, code), tags[i]]
                    run = ""
                run += b[i]
            out.append(_wrap("ins", run, code))
        return "".join(out) + tags[len(b)]

    def merge(self, old: str, new: str) -> str:
        """One new block with the words that differ from the old one marked."""
        if new.startswith("<tr>"):
            old_cells = iter([m[2] for m in _CELL_RE.finditer(old)])
            return _CELL_RE.sub(lambda m: m[1] + self.words(next(old_cells), m[2]) + m[3], new)
        (_, old_body, _), (start, body, end) = _split(old), _split(new)
        return start + self.words(old_body, body, code=new.startswith("<pre")) + end


def _lift_tags(tokens: list[str]) -> tuple[list[str], list[str]]:
    words, tags = [], [""]
    for token in tokens:
        if _TAG_RE.fullmatch(token):
            tags[-1] += token
        else:
            words.append(token)
            tags.append("")
    return words, tags


def _wrap(how: str, text: str, code: bool) -> str:
    return f'<{how} data-diff="{how}">{text}</{how}>' if text.strip() or (code and text) else text * (how == "ins")


def _without_ids(html: str) -> str:
    """An id belongs to the new page: a removed copy would take its links."""
    return _ID_RE.sub(r"\1", html)


def _chunks(html: str) -> list[str]:
    out, end = [], 0
    for m in _CHUNK_RE.finditer(html):
        out += [html[end : m.start()], m[0]]
        end = m.end()
    out.append(html[end:])
    return [chunk for chunk in out if chunk.strip()]


def _is_box(chunk: str) -> bool:
    return _BOX_RE.fullmatch(chunk) is not None


def _kind(chunk: str) -> str:
    """Only blocks of one kind can be an edit of each other."""
    if chunk.startswith(('<pre class="mermaid">', '<div class="math">', "<hr")):
        return ""  # drawn from its whole source, so never marked inside
    if chunk.startswith("<tr>"):
        return f"tr{len(_CELL_RE.findall(chunk))}"
    m = re.match(r"<(h[1-6]|pre)\b", chunk)
    return m[1] if m else "p"


def _split(block: str) -> tuple[str, str, str]:
    m = re.fullmatch(r"(<pre\b[^>]*><code\b[^>]*>|<(?:p|h[1-6])\b[^>]*>)(.*)(</code></pre>|</\w+>)", block, re.DOTALL)
    return (m[1], m[2], m[3]) if m else ("", block, "")


def _comparable(chunk: str) -> list[str]:
    word_re = _CODE_WORD_RE if chunk.startswith("<pre") else _TEXT_WORD_RE
    return [m[0] for m in word_re.finditer(chunk) if m[0].strip() and not _TAG_RE.fullmatch(m[0])]


def _mark(block: str, how: str, *, inline: bool = True) -> str:
    """A block that is new, or removed, as a whole."""
    if how == "del":
        block = _without_ids(block)
    if not _kind(block):
        return f'<div data-diff="{how}">{block}</div>'
    if re.match(r"<(?:tr|p|h[1-6]|pre)\b", block):
        return re.sub(r"^<\w+", rf'\g<0> data-diff="{how}"', block)
    return _wrap(how, block, code=False) if inline else f'<p data-diff="{how}">{block}</p>'


def _step(open_boxes: list[str], box: str) -> bool:
    """Follows one tag; False where HTML does not allow it."""
    name = re.sub(r"^</?(\w+).*", r"\1", box, flags=re.DOTALL)
    parent = open_boxes[-1] if open_boxes else ""
    if box.startswith("</"):
        return bool(open_boxes) and open_boxes.pop() == name
    open_boxes.append(name)
    if parent in ("ul", "ol") or name == "li":
        return parent in ("ul", "ol") and name == "li"
    if parent in ("table", "thead", "tbody") or name in ("thead", "tbody"):
        return parent == "table" and name in ("thead", "tbody")
    return True


def _is_whole(chunks: list[str], open_boxes: list[str]) -> bool:
    """Whether these are complete elements that may stand where we are."""
    boxes = list(open_boxes)
    for chunk in chunks:
        if _is_box(chunk) and (not _step(boxes, chunk) or len(boxes) < len(open_boxes)):
            return False
    return len(boxes) == len(open_boxes)


def _whole_elements(chunks: list[str]) -> bool:
    depth = 0
    for chunk in chunks:
        if _is_box(chunk):
            depth += -1 if chunk.startswith("</") else 1
        if depth < 0:
            return False
    return depth == 0


def _shift_to_whole(old: list[str], start: int, end: int, low: int, high: int) -> int:
    """How far to move `old[start:end]`, within `low` and `high`, to get whole elements."""
    for step in (-1, 1):
        for moved in range(step, step * (_MAX_SHIFT + 1), step):
            passed = min(moved, moved - step)
            # The run may pass what it takes in at its other end, and only that.
            if start + moved < low or end + moved > high or old[start + passed] != old[end + passed]:
                break
            if _whole_elements(old[start + moved : end + moved]):
                return moved
    return 0


def _align_removals(old: list[str], spans: list[tuple[bool, list[int]]]) -> None:
    """Moves each removed run to where it is made of whole elements.

    Of `<li>a</li> <li>b</li>` without the first item, a comparison may as well
    say that `a</li> <li>` went. Both readings are true; only one can be shown.
    """
    for n, (equal, span) in enumerate(spans):
        if equal or span[2] != span[3] or _whole_elements(old[span[0] : span[1]]):
            continue
        before, after = spans[n - 1][1], spans[n + 1][1]
        moved = _shift_to_whole(old, span[0], span[1], before[0], after[1])
        span[:] = [i + moved for i in span]
        before[1], before[3], after[0], after[2] = span[0], span[2], span[1], span[3]


class _Output:
    """The page being written, and which containers are open at its end."""

    def __init__(self) -> None:
        self.html: list[str] = []
        self.open: list[str] = []

    def keep(self, chunk: str) -> None:
        if _is_box(chunk):
            _step(self.open, chunk)
        self.html.append(chunk)

    def remove(self, chunks: list[str]) -> None:
        """Puts removed blocks in, with their containers when these are whole.

        Half of one, such as `</li><li>`, would divide the new page's own item.
        """
        if _is_whole(chunks, self.open):
            opened = list(self.open)
            for chunk in chunks:
                if _is_box(chunk):
                    _step(opened, chunk)
                    self.html.append(_without_ids(chunk))
                else:
                    self.html.append(self._placed(chunk, opened, inline=True))
        else:
            self.html += [self._placed(c, self.open, inline=False) for c in chunks if not _is_box(c)]

    @staticmethod
    def _placed(chunk: str, open_boxes: list[str], *, inline: bool) -> str:
        """A removed block, made valid where a list or a table has to hold it."""
        parent = open_boxes[-1] if open_boxes else ""
        marked = _mark(chunk, "del", inline=inline)
        if chunk.startswith("<tr>"):
            in_table = parent in ("table", "thead", "tbody")
            row = marked if in_table else f"<table><tbody>{marked}</tbody></table>"
            return f"<li>{row}</li>" if parent in ("ul", "ol") else row
        if parent in ("ul", "ol"):
            return f"<li>{marked}</li>"
        if parent in ("table", "thead", "tbody"):
            return f'<tr><td colspan="99">{marked}</td></tr>'
        return marked


def diff_rendered(old_html: str, new_html: str) -> RenderedDiff | None:
    """The new page with its changes marked, or None when it is too large."""
    if len(old_html) + len(new_html) > MAX_HTML_LENGTH:
        return None
    old, new = _chunks(old_html), _chunks(new_html)
    differ, out = _Differ(), _Output()
    same = changed = 0.0
    old_plain = [_without_ids(c) for c in old]
    spans = list(differ.opcodes(old_plain, [_without_ids(c) for c in new]))
    _align_removals(old_plain, spans)
    for equal, (a1, a2, b1, b2) in spans:
        if equal:
            for chunk in new[b1:b2]:
                out.keep(chunk)
                same += not _is_box(chunk)
            continue
        gone, at = old[a1:a2], 0
        changed += sum(not _is_box(c) for c in gone)
        words = {i: (_kind(c), _comparable(c)) for i, c in enumerate(gone) if not _is_box(c)}
        for chunk in new[b1:b2]:
            if _is_box(chunk):
                out.keep(chunk)
                continue
            kind, mine = _kind(chunk), _comparable(chunk)
            near = [i for i in range(at, min(len(gone), at + _LOOKAHEAD)) if kind and words.get(i, ("",))[0] == kind]
            likeness = {i: differ.similarity(words[i][1], mine) for i in near}
            source = max(near, key=likeness.__getitem__, default=0)
            if not likeness.get(source):
                out.keep(_mark(chunk, "ins"))
                changed += 1
            else:
                out.remove(gone[at:source])
                out.keep(differ.merge(gone[source], chunk))
                # It was counted whole, as one of `gone`.
                same += likeness[source]
                changed -= likeness[source]
                at = source + 1
        out.remove(gone[at:])
    return RenderedDiff("".join(out.html), changed / max(1, same + changed))
