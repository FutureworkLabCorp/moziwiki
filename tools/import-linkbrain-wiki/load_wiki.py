"""Loads the converted pages into the running wiki through its own JSON API.

Goes through `PUT /pages/{path}` rather than writing files into WIKI_ROOT
directly, so every page gets a real SimpleRCS history entry instead of
appearing as a "live file, no history yet" row.

Usage:  python load_wiki.py <converted-dir> [base-url]
"""

import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

AUTHOR = "linkbrain-wiki-import"


def _check_base_url(base: str) -> None:
    """Rejects anything but http(s).

    `base` comes from argv and is handed to `urlopen`, which happily opens
    `file:` and other schemes -- a URL that silently reads the local disk
    instead of talking to the wiki is not a failure mode worth allowing in a
    tool whose whole job is to PUT content somewhere.
    """
    if not base.startswith(("http://", "https://")):
        raise SystemExit(f"base url must be http(s): {base!r}")


def put(base: str, rel: str, content: str) -> tuple[int, str]:
    url = f"{base}/pages/" + urllib.parse.quote(rel)
    payload = f'{{"content": {json_str(content)}, "message": "Import from linkBrain-server GitHub wiki"}}'
    req = urllib.request.Request(  # noqa: S310 -- scheme checked by _check_base_url
        url,
        data=payload.encode("utf-8"),
        method="PUT",
        headers={"Content-Type": "application/json", "X-Wiki-Author": AUTHOR},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 -- scheme checked by _check_base_url
            return resp.status, ""
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")[:300]


def json_str(value: str) -> str:
    import json

    return json.dumps(value)


def main() -> int:
    src = Path(sys.argv[1])
    base = sys.argv[2] if len(sys.argv) > 2 else "http://127.0.0.1:8000"
    _check_base_url(base)

    files = sorted(src.rglob("*.md"))
    ok = 0
    failures: list[tuple[str, int, str]] = []
    for path in files:
        rel = path.relative_to(src).as_posix()
        status, detail = put(base, rel, path.read_text(encoding="utf-8"))
        if status in (200, 201):
            ok += 1
        else:
            failures.append((rel, status, detail))

    print(f"loaded {ok}/{len(files)} pages")
    for rel, status, detail in failures:
        print(f"  FAIL {status}  {rel}\n       {detail}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
