"""Maps every [[wikilink]] in the GitHub wiki onto a real page file.

GitHub Wiki treats spaces and hyphens as the same character in a page name,
so `[[System Overview]]` and `[[System-Overview]]` both open
`System-Overview.md`. simplercs-wiki resolves by EXACT filename instead, so
every link has to be rewritten to whichever spelling the file actually uses.
This script builds that mapping and reports what cannot be resolved at all
(i.e. links already broken in the source).
"""

import re
import sys
import unicodedata
from collections import Counter
from pathlib import Path

SRC = Path()  # assigned from argv in main()
LINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def github_key(name: str) -> str:
    """GitHub Wiki's page-name equivalence: hyphens and spaces interchangeable,
    case-insensitive."""
    return unicodedata.normalize("NFC", name.replace("-", " ").strip().casefold())


def main() -> int:
    global SRC  # noqa: PLW0603 -- set once, from argv, before anything reads it
    SRC = Path(sys.argv[1])
    pages = sorted(p.stem for p in SRC.glob("*.md"))
    by_key: dict[str, list[str]] = {}
    for stem in pages:
        by_key.setdefault(github_key(stem), []).append(stem)

    collisions = {k: v for k, v in by_key.items() if len(v) > 1}
    print(f"pages: {len(pages)}   distinct github keys: {len(by_key)}")
    if collisions:
        print(f"!! filename collisions under GitHub normalization: {collisions}")

    targets = Counter()
    for f in SRC.glob("*.md"):
        for raw in LINK_RE.findall(f.read_text(encoding="utf-8")):
            target = raw.split("|", 1)[0].strip()
            targets[target] += 1

    resolved, broken = {}, {}
    for target, count in targets.items():
        hits = by_key.get(github_key(target))
        if hits:
            resolved[target] = min(hits)
        else:
            broken[target] = count

    _report(targets, resolved, broken)
    return 0


def _report(targets: Counter, resolved: dict[str, str], broken: dict[str, int]) -> None:
    print(f"\nlink instances: {sum(targets.values())}   unique targets: {len(targets)}")
    print(f"  resolvable:   {sum(targets[t] for t in resolved)} instances / {len(resolved)} targets")
    print(f"  UNRESOLVABLE: {sum(broken.values())} instances / {len(broken)} targets")

    rewrites = {t: f for t, f in resolved.items() if t != f}
    print(f"\ntargets needing a rewrite (spelling differs from filename): {len(rewrites)}")
    for t, f in sorted(rewrites.items())[:15]:
        print(f"    [[{t}]]  ->  [[{f}]]   ({targets[t]}x)")
    if len(rewrites) > 15:
        print(f"    ... and {len(rewrites) - 15} more")

    if broken:
        print("\nbroken in the SOURCE (no such page anywhere):")
        for t, c in sorted(broken.items(), key=lambda kv: -kv[1]):
            print(f"    [[{t}]]   ({c}x)")


if __name__ == "__main__":
    sys.exit(main())
