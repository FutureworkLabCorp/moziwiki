"""Finding pages by name, as MoniWiki's `?action=titleindex&q=` does.

A name is found by any part of it, by its Hangul initials (ㅎㅇㄹ for 회의록), and
while its last syllable is still being typed: 회으 is on the way to 회의, 각 to 가구.
"""

import re
from collections.abc import Iterable

from moziwiki.markup import page_name
from moziwiki.plugins import fold

_INITIALS = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
#: By the place a final consonant has in a syllable's code point; 0 is none.
_FINALS = " ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ"
#: The finals typed as two consonants. The second may begin the next syllable.
_PAIRS = dict(
    zip("ㄳㄵㄶㄺㄻㄼㄽㄾㄿㅀㅄ", zip("ㄱㄴㄴㄹㄹㄹㄹㄹㄹㄹㅂ", "ㅅㅈㅎㄱㅁㅂㅅㅌㅍㅎㅅ", strict=True), strict=True)
)
#: ㅗ, ㅜ and ㅡ begin that many vowels, which come right after them: ㅘ ㅙ ㅚ, ㅝ ㅞ ㅟ, ㅢ.
_VOWELS = {8: 3, 13: 3, 18: 1}


def _typed(char: str) -> str:
    """A pattern for `char`: an initial stands for every syllable it begins.
    Input methods write some two initials as one: ㅂㄱㅅ comes as ㅂㄳ."""
    if char in _PAIRS:
        return f"(?:{char}|{''.join(map(_typed, _PAIRS[char]))})"
    if char not in _INITIALS:
        return re.escape(char)
    first = ord("가") + _INITIALS.index(char) * 588
    return f"[{char}{chr(first)}-{chr(first + 587)}]"


def _unfinished(char: str) -> str:
    """A pattern for the last character, which may lack a part of its vowel or of
    its final, or hold the consonant that the next syllable begins with."""
    if not "가" <= char <= "힣":
        return _typed(char)
    final = (ord(char) - ord("가")) % 28
    bare = chr(ord(char) - final)
    if not final:
        more = _VOWELS.get((ord(char) - ord("가")) // 28 % 21, 0)
        return f"[{char}-{chr(ord(char) + more * 28 + 27)}]"
    longer = "".join(chr(ord(bare) + _FINALS.index(pair)) for pair in _PAIRS if _PAIRS[pair][0] == _FINALS[final])
    kept, moved = _PAIRS.get(_FINALS[final], (" ", _FINALS[final]))
    return f"(?:[{char}{longer}]|{chr(ord(bare) + _FINALS.index(kept))}{_typed(moved)})"


def find(paths: Iterable[str], query: str, limit: int) -> list[str]:
    """The pages whose name has every word of `query`. Those called so come
    first, then those that begin with it, and last those only in such a folder."""
    wanted = fold(query[:200]).strip()  # no file name is longer, and each word is looked for in every name
    if not wanted:
        return []
    *words, last = wanted.split()
    patterns = [re.compile("".join(map(_typed, word))) for word in words]
    patterns.append(re.compile("".join(map(_typed, last[:-1])) + _unfinished(last[-1])))
    hits = []
    for path in paths:
        name = fold(page_name(path))
        if all(pattern.search(name) for pattern in patterns):
            own = name.rsplit("/", 1)[-1]
            at = patterns[0].search(own)
            hits.append((wanted not in (name, own), at is None, at is None or at.start() > 0, name, path))
    return [hit[-1] for hit in sorted(hits)[:limit]]
